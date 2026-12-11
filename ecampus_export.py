#!/usr/bin/env python3
"""
ecampus_export.py - Export a course from eCampus (ULiège Blackboard Ultra,
https://www.ecampus.uliege.be) so you can study it with Claude.

  1. Opens Opera GX (or another browser). YOU log in yourself; the script never
     sees your password.
  2. You press Enter. It asks eCampus (read-only, GET requests only) for your
     courses and the content tree of the course(s) you choose.
  3. It downloads every file (PDF, slides, Word...), keeps the text of every
     document page, and lists links and videos it can't download.
  4. It writes one upload-ready Markdown file per course into
     lola_export/CLAUDE_UPLOAD/ (named EC_...md) and the original files into
     lola_export/files/ecampus/<course>/.

Run again later: files already downloaded are skipped, new ones are listed in
CLAUDE_UPLOAD/EC_NOUVEAUTES.md.

Usage:   python ecampus_export.py --opera --course "Analyse des organisations"
         python ecampus_export.py --opera --course-url https://www.ecampus.uliege.be/ultra/courses/_12345_1/outline
"""

from __future__ import annotations

import argparse
import html as htmlmod
import json
import re
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

try:
    from playwright.sync_api import sync_playwright, Error as PlaywrightError
except ImportError:
    sys.exit("Missing dependency. Run:  pip install -r requirements.txt  &&  playwright install chromium")

from lola_export import find_opera_gx, free_port, slugify, norm_text, log  # same folder

try:
    import html2text
except ImportError:
    html2text = None
try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

BASE = "https://www.ecampus.uliege.be"
PUB = "/learn/api/public/v1"
PRIV = "/learn/api/v1"
SKIP_EXT = {".mp4", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".m4a", ".webm"}


def html_to_text(h: str) -> str:
    if not h:
        return ""
    if html2text:
        conv = html2text.HTML2Text()
        conv.body_width = 0
        conv.ignore_images = True
        t = conv.handle(h)
    else:
        t = re.sub(r"<(br|/p|/div|/li|/h\d)[^>]*>", "\n", h, flags=re.I)
        t = htmlmod.unescape(re.sub(r"<[^>]+>", "", t))
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def office_text(path: Path) -> str:
    """Text of .pptx / .docx / .xlsx without extra libraries."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if path.suffix.lower() == ".pptx":
                slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                                key=lambda n: int(re.findall(r"\d+", n)[0]))
                notes = {int(re.findall(r"\d+", n)[0]): n for n in names if re.match(r"ppt/notesSlides/notesSlide\d+\.xml$", n)}
                out = []
                for n in slides:
                    i = int(re.findall(r"\d+", n)[0])
                    x = z.read(n).decode("utf8", "replace")
                    paras = ["".join(re.findall(r"<a:t>(.*?)</a:t>", p)) for p in re.findall(r"<a:p>(.*?)</a:p>", x, re.S)]
                    txt = "\n".join(htmlmod.unescape(p) for p in paras if p.strip())
                    if i in notes:
                        nx = z.read(notes[i]).decode("utf8", "replace")
                        nt = " ".join(htmlmod.unescape(t) for t in re.findall(r"<a:t>(.*?)</a:t>", nx) if t.strip() and not t.strip().isdigit())
                        if nt:
                            txt += "\n(notes) " + nt
                    out.append(f"[slide {i}]\n{txt}")
                return "\n\n".join(out)
            if path.suffix.lower() == ".docx":
                x = z.read("word/document.xml").decode("utf8", "replace")
                paras = ["".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", p)) for p in re.findall(r"<w:p[ >].*?</w:p>", x, re.S)]
                return "\n".join(htmlmod.unescape(p) for p in paras if p.strip())
            if path.suffix.lower() == ".xlsx" and "xl/sharedStrings.xml" in names:
                x = z.read("xl/sharedStrings.xml").decode("utf8", "replace")
                return "\n".join(htmlmod.unescape(t) for t in re.findall(r"<t[^>]*>(.*?)</t>", x))
    except Exception as e:
        log(f"   (couldn't read text from {path.name}: {str(e)[:80]})")
    return ""


def file_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf" and PdfReader:
        try:
            parts = []
            for i, pg in enumerate(PdfReader(str(path)).pages, 1):
                t = (pg.extract_text() or "").strip()
                if t:
                    parts.append(f"[page {i}]\n{t}")
            return "\n\n".join(parts)
        except Exception as e:
            log(f"   (couldn't read text from {path.name}: {str(e)[:80]})")
            return ""
    if ext in (".pptx", ".docx", ".xlsx"):
        return office_text(path)
    if ext in (".txt", ".md", ".csv"):
        return path.read_text(errors="replace")
    return ""


class ECampus:
    def __init__(self, args):
        self.a = args
        self.root = Path(args.out)
        self.upload = self.root / "CLAUDE_UPLOAD"
        self.files = self.root / "files" / "ecampus"
        self.debug = self.files / "_debug"
        for d in (self.upload, self.files):
            d.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "ecampus_state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.is_file() and not args.fresh else {"files": {}}
        self.news: list[str] = []
        self.dumps = 0

    # ---------- HTTP (inside the logged-in browser session, GET only) ----------
    def get(self, path: str):
        url = path if path.startswith("http") else BASE + path
        r = self.ctx.request.get(url, headers={"Accept": "application/json"}, timeout=60000)
        if self.a.debug and self.dumps < 400:
            self.debug.mkdir(parents=True, exist_ok=True)
            self.dumps += 1
            body = r.text()[:200000] if r.ok else r.text()[:2000]
            (self.debug / f"{self.dumps:03d}_{slugify(path, 90)}.json").write_text(f"// {r.status} {url}\n{body}", encoding="utf-8")
        if r.status in (401, 403):
            return None
        if not r.ok:
            return None
        try:
            return r.json()
        except Exception:
            return None

    def get_all(self, path: str) -> list | None:
        out, nxt, first = [], path, True
        while nxt:
            j = self.get(nxt)
            if j is None:
                return None if first else out
            first = False
            out += j.get("results", []) if isinstance(j, dict) else []
            nxt = (j.get("paging") or {}).get("nextPage") if isinstance(j, dict) else None
        return out

    # ---------- courses ----------
    def me(self) -> dict | None:
        for p in (PRIV + "/users/me", PUB + "/users/me"):
            j = self.get(p)
            if j and j.get("id"):
                return j
        return None

    def my_courses(self, uid: str) -> list[dict]:
        out = []
        for p in (f"{PUB}/users/{uid}/courses?expand=course&limit=200",
                  f"{PRIV}/users/{uid}/memberships?expand=course&limit=200"):
            res = self.get_all(p)
            if res:
                for m in res:
                    c = m.get("course") or {}
                    cid = c.get("id") or m.get("courseId")
                    if cid:
                        out.append({"id": cid, "name": c.get("name") or c.get("displayName") or cid,
                                    "code": c.get("courseId") or c.get("displayId") or ""})
                if out:
                    return out
        return out

    # ---------- content tree ----------
    def children(self, cid: str, parent: str | None) -> list[dict]:
        if parent is None:
            res = self.get_all(f"{PUB}/courses/{cid}/contents?limit=200")
            if res is None:
                res = self.get_all(f"{PRIV}/courses/{cid}/contents/ROOT/children?limit=200")
        else:
            res = self.get_all(f"{PUB}/courses/{cid}/contents/{parent}/children?limit=200")
            if res is None:
                res = self.get_all(f"{PRIV}/courses/{cid}/contents/{parent}/children?limit=200")
        return res or []

    def walk(self, cid: str, parent: str | None, trail: list[str], out: list[dict], depth=0) -> None:
        if depth > 12:
            return
        for it in self.children(cid, parent):
            title = (it.get("title") or "(sans titre)").strip()
            handler = ((it.get("contentHandler") or {}).get("id")) or it.get("contentHandlerId") or ""
            rec = {"id": it.get("id"), "title": title, "trail": trail + [title], "handler": handler,
                   "body": it.get("body") or it.get("description") or "", "raw": it}
            out.append(rec)
            if it.get("hasChildren") or handler in ("resource/x-bb-folder", "resource/x-bb-lesson", "resource/x-bb-module-page"):
                self.walk(cid, it.get("id"), trail + [title], out, depth + 1)

    # ---------- downloads ----------
    def save_bytes(self, folder: Path, name: str, body: bytes) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip() or "fichier"
        p = folder / name
        if p.exists() and p.read_bytes() != body:
            p = folder / f"{p.stem}_{len(body)}{p.suffix}"
        p.write_bytes(body)
        return p

    def download(self, key: str, url: str, folder: Path, fallback_name: str) -> dict | None:
        if key in self.state["files"] and Path(self.state["files"][key]["path"]).is_file():
            return self.state["files"][key] | {"new": False}
        r = self.ctx.request.get(url if url.startswith("http") else BASE + url, timeout=120000)
        if not r.ok:
            log(f"   ! couldn't download {fallback_name} ({r.status})")
            return None
        body = r.body()
        if len(body) > self.a.max_file_mb * 1e6:
            log(f"   - skipped (too big): {fallback_name}")
            return None
        name = fallback_name
        cd = r.headers.get("content-disposition", "")
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)', cd)
        if m:
            from urllib.parse import unquote
            name = unquote(m.group(1))
        if Path(name).suffix.lower() in SKIP_EXT:
            return None
        p = self.save_bytes(folder, name, body)
        info = {"path": str(p), "name": p.name, "text": file_text(p)}
        self.state["files"][key] = info
        self.news.append(f"- Nouveau fichier : {p.name}")
        log(f"   + {p.name}")
        return info | {"new": True}

    def export_course(self, course: dict) -> None:
        cid = course["id"]
        log(f"\n== {course['name']} ({cid})")
        items: list[dict] = []
        self.walk(cid, None, [], items)
        if not items:
            log("   ! No content returned. Run again with --debug and send the files/ecampus/_debug folder to Claude.")
            return
        folder = self.files / slugify(course["name"], 60)
        sections, contents_list = [], []
        for it in items:
            h, raw = it["handler"], it["raw"]
            path = " > ".join(it["trail"])
            contents_list.append(("  " * (len(it["trail"]) - 1)) + f"- {it['title']}")
            parts = []
            body = it["body"]
            if isinstance(body, dict):
                body = body.get("rawText") or body.get("displayText") or ""
            txt = html_to_text(body)
            if txt:
                parts.append(txt)
            # links and videos
            url = (raw.get("contentHandler") or {}).get("url") or ""
            if h in ("resource/x-bb-externallink",) and url:
                parts.append(f"Lien externe : {url}")
            if "blti" in h or "lti" in h:
                parts.append("(Outil externe / vidéo : à ouvrir sur eCampus, pas téléchargeable par l'outil.)")
            if h.startswith("resource/x-bb-asmt") or "assessment" in h:
                parts.append("(Test / devoir : non exporté.)")
            # attachments (files and documents)
            files_here = []
            if h in ("resource/x-bb-file", "resource/x-bb-document", "resource/x-bb-assignment") or raw.get("hasAttachments"):
                atts = self.get_all(f"{PUB}/courses/{cid}/contents/{it['id']}/attachments") or []
                for at in atts:
                    info = self.download(f"att:{cid}:{it['id']}:{at.get('id')}",
                                         f"{PUB}/courses/{cid}/contents/{it['id']}/attachments/{at.get('id')}/download",
                                         folder / slugify(" - ".join(it["trail"][:-1]) or "racine", 60),
                                         at.get("fileName") or it["title"])
                    if info:
                        files_here.append(info)
            # private-API file items
            det = raw.get("contentDetail") or {}
            fobj = (det.get("resource/x-bb-file") or {}).get("file") or {}
            if fobj.get("permanentUrl") and not files_here:
                info = self.download(f"perm:{fobj['permanentUrl']}", fobj["permanentUrl"],
                                     folder / slugify(" - ".join(it["trail"][:-1]) or "racine", 60),
                                     fobj.get("fileName") or it["title"])
                if info:
                    files_here.append(info)
            # files embedded inside document pages (Ultra)
            for xid in sorted(set(re.findall(r"bbcswebdav/(xid-\d+_\d+)", str(raw)))):
                info = self.download(f"xid:{xid}", f"/bbcswebdav/{xid}",
                                     folder / slugify(" - ".join(it["trail"][:-1]) or "racine", 60), it["title"])
                if info:
                    files_here.append(info)
            sec = f"\n\n{'-' * 60}\n## {it['title']}\nEmplacement : {path}\n"
            if parts:
                sec += "\n" + "\n\n".join(parts) + "\n"
            for f in files_here:
                sec += (f"\n### FICHIER : {f['name']}\nOriginal : {f['path']}\n\n"
                        + (f["text"] or "(texte non extrait : envoie l'original à Claude)") + "\n")
            if parts or files_here:
                sections.append(sec)
        header = (f"# {course['name']} (eCampus)\n\n"
                  "Matière exportée de eCampus (ULiège) pour étudier avec Claude.\n\n"
                  "Plan du cours :\n" + "\n".join(contents_list) + "\n")
        content = header + "".join(sections)
        base = "EC_" + slugify(course["name"], 60)
        for old in self.upload.glob(base + "*.md"):
            old.unlink()
        lim = self.a.split_chars
        chunks = [content[i:i + lim] for i in range(0, len(content), lim)] or [content]
        for i, ch in enumerate(chunks, 1):
            name = f"{base}.md" if len(chunks) == 1 else f"{base}_part{i}.md"
            (self.upload / name).write_text(ch if i == 1 else f"# {course['name']} (suite, partie {i})\n\n" + ch, encoding="utf-8")
        log(f"   -> {len(items)} éléments, fichier : CLAUDE_UPLOAD/{base}.md")

    # ---------- main ----------
    def run(self) -> None:
        a = self.a
        with sync_playwright() as pw:
            proc = None
            exe = a.cdp_browser or (find_opera_gx() if a.opera else "")
            if a.opera and not exe:
                sys.exit("Opera GX introuvable. Donne le chemin avec --cdp-browser \"C:\\...\\opera.exe\"")
            if exe:
                import subprocess, urllib.request
                port = free_port()
                profile = Path(a.profile).resolve().with_name(Path(a.profile).name + "-" + Path(exe).stem.lower())
                profile.mkdir(parents=True, exist_ok=True)
                proc = subprocess.Popen([exe, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                                         "--no-first-run", "--no-default-browser-check", "about:blank"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                ep = f"http://127.0.0.1:{port}"
                for _ in range(60):
                    try:
                        urllib.request.urlopen(ep + "/json/version", timeout=1).read(); break
                    except OSError:
                        time.sleep(0.5)
                else:
                    proc.terminate()
                    sys.exit("Ferme TOUTES les fenêtres Opera GX (aussi dans la barre des tâches), puis relance.")
                browser = pw.chromium.connect_over_cdp(ep)
                self.ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            else:
                browser = None
                self.ctx = pw.chromium.launch_persistent_context(str(Path(a.profile).resolve()), headless=False,
                                                                 viewport={"width": 1280, "height": 900})
            page = self.ctx.new_page()
            try:
                page.bring_to_front()
            except PlaywrightError:
                pass
            page.goto(BASE + "/ultra/course", wait_until="domcontentloaded", timeout=90000)
            print("\n>>> Connecte-toi à eCampus dans la fenêtre qui vient de s'ouvrir (ULiège ID),")
            print(">>> attends de voir la liste de tes cours, puis reviens ici et appuie sur Entrée.")
            input()
            me = self.me()
            if not me:
                print("Je ne te vois pas connecté. Vérifie que la page eCampus affiche tes cours, puis appuie sur Entrée.")
                input()
                me = self.me()
            if not me:
                a.debug = True
                self.get(PRIV + "/users/me")
                sys.exit("Impossible de lire ton compte eCampus. Envoie le dossier lola_export/files/ecampus/_debug à Claude.")
            log(f"Connecté : {me.get('userName') or me.get('id')}")

            courses = []
            for u in a.course_url:
                m = re.search(r"(_\d+_\d+)", u)
                if m:
                    courses.append({"id": m.group(1), "name": a.course[0] if a.course else m.group(1), "code": ""})
            if not courses:
                allc = self.my_courses(me["id"])
                if not allc:
                    sys.exit("Je n'arrive pas à lister tes cours. Ouvre le cours sur eCampus, copie l'adresse "
                             "(…/ultra/courses/_12345_1/…) et relance avec --course-url \"<adresse>\".")
                if a.course:
                    courses = [c for c in allc if any(all(w in norm_text(c["name"] + " " + c["code"]) for w in norm_text(q).split())
                                                      for q in a.course)]
                if not courses:
                    print("\nTes cours eCampus :")
                    for i, c in enumerate(allc, 1):
                        print(f"  {i:2d}. {c['name']}  {c['code']}")
                    sel = input("\nNuméro(s) du/des cours à exporter (ex. 3 ou 3,5) : ")
                    courses = [allc[int(x) - 1] for x in re.findall(r"\d+", sel) if 0 < int(x) <= len(allc)]
            for c in courses:
                self.export_course(c)
            self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
            news = self.upload / "EC_NOUVEAUTES.md"
            news.write_text("# Nouveautés eCampus\n\n" + ("\n".join(self.news) if self.news else "Rien de nouveau.") + "\n", encoding="utf-8")
            log("\n" + "=" * 60)
            log(f" Fini ! {len(self.news)} nouveau(x) fichier(s).")
            log(f" À envoyer à Claude : {self.upload.resolve()}  (fichiers EC_...md)")
            log("=" * 60)
            try:
                if browser:
                    browser.close()
                else:
                    self.ctx.close()
            except PlaywrightError:
                pass
            if proc:
                proc.terminate()


def main() -> None:
    ap = argparse.ArgumentParser(description="Export a course from eCampus (ULiège Blackboard Ultra) for studying with Claude.")
    ap.add_argument("--course", action="append", default=[], help='part of the course name, e.g. --course "Analyse des organisations"')
    ap.add_argument("--course-url", action="append", default=[], help="the course address copied from eCampus (…/ultra/courses/_12345_1/…)")
    ap.add_argument("--out", default="lola_export", help="output folder (default: lola_export, next to the Lola export)")
    ap.add_argument("--opera", action="store_true", help="use your installed Opera GX browser")
    ap.add_argument("--cdp-browser", default="", help="path to any Chromium-based browser to use")
    ap.add_argument("--profile", default=".browser-profile", help="folder that keeps your login between runs")
    ap.add_argument("--max-file-mb", type=float, default=150)
    ap.add_argument("--split-chars", type=int, default=1_500_000)
    ap.add_argument("--fresh", action="store_true", help="download everything again")
    ap.add_argument("--debug", action="store_true", help="save the raw eCampus answers to files/ecampus/_debug (to send to Claude if something fails)")
    ECampus(ap.parse_args()).run()


if __name__ == "__main__":
    main()
