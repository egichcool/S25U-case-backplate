#!/usr/bin/env python3
"""
Локальный и облачный веб-сервер HueForge Cutter Studio v2 (Samsung Galaxy A57 5G + S25 Ultra).
Работает на стандартной библиотеке Python (http.server) + cut_hueforge.py (manifold3d).
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import tempfile
import traceback
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Tuple
from urllib.parse import parse_qs, urlparse

from cut_hueforge import BASE_DIR, PHONE_PROFILES, TEMPLATES_DIR, cut_hueforge_to_s25u

STATIC_DIR = BASE_DIR / "static"
DEMO_DIR = BASE_DIR / "demo_hueforges"
BUMPERS_DIR = BASE_DIR / "bumpers"


DEMO_FILES = {
    "fuji": {
        "path": DEMO_DIR / "Fuji_Sunset_100x180mm.stl",
        "filename": "Fuji_Sunset_100x180mm.stl",
        "swaps": (
            "Start with Black PLA\n"
            "At layer #8 (0.72mm) swap to Crimson Red\n"
            "At layer #12 (1.04mm) swap to Warm Orange\n"
            "At layer #17 (1.44mm) swap to Jade White for the rest."
        ),
    },
    "seigaiha": {
        "path": DEMO_DIR / "Seigaiha_Pattern_140x140mm.stl",
        "filename": "Seigaiha_Pattern_140x140mm.stl",
        "swaps": (
            "Start with Charcoal Black\n"
            "At layer #10 (0.88mm) swap to Deep Indigo\n"
            "At layer #15 (1.28mm) swap to Cyan Turquoise\n"
            "At layer #20 (1.68mm) swap to Ivory White"
        ),
    },
}


class CutterRequestHandler(BaseHTTPRequestHandler):
    server_version = "HueForgeCutterStudio/2.0"

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def _send_json(self, payload: dict, status: int = 200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, file_path: Path, download_name: str | None = None):
        if not file_path.is_file():
            self._send_json({"error": f"File not found: {file_path.name}"}, status=404)
            return
        ctype, _ = mimetypes.guess_type(str(file_path))
        if file_path.suffix.lower() == ".stl":
            ctype = "model/stl"
        elif file_path.suffix.lower() == ".svg":
            ctype = "image/svg+xml"
        elif not ctype:
            ctype = "application/octet-stream"

        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._serve_file(STATIC_DIR / "index.html")
            return

        if path == "/api/contours":
            phone = qs.get("phone", ["a57"])[0]
            if phone not in PHONE_PROFILES:
                phone = "s25u"
            cpath = PHONE_PROFILES[phone]["contours"]
            data = json.loads(cpath.read_text(encoding="utf-8"))
            self._send_json(data)
            return

        if path == "/api/demo-meta":
            key = qs.get("id", ["fuji"])[0]
            if key not in DEMO_FILES:
                self._send_json({"error": "Unknown demo id"}, status=404)
                return
            info = DEMO_FILES[key]
            self._send_json({
                "id": key,
                "filename": info["filename"],
                "swaps": info["swaps"],
                "stl_url": f"./api/demo-stl?id={key}",
            })
            return

        if path == "/api/demo-stl":
            key = qs.get("id", ["fuji"])[0]
            if key not in DEMO_FILES:
                self._send_json({"error": "Unknown demo id"}, status=404)
                return
            info = DEMO_FILES[key]
            self._serve_file(info["path"], download_name=info["filename"])
            return

        if path.startswith("/bumpers/"):
            fname = Path(path).name
            allowed_bumpers = {
                "1_A57_Bumper_PLA_PETG.stl",
                "1_A57_Bumper_TPU_Flex.stl",
                "1_A32_4G_Bumper_PLA_PETG.stl",
                "1_A32_4G_Bumper_TPU_Flex.stl",
                "1_S25U_Bumper_PLA_PETG.stl",
                "1_S25U_Bumper_TPU_Flex.stl",
            }
            if fname in allowed_bumpers:
                self._serve_file(BUMPERS_DIR / fname, download_name=fname)
                return
            self._send_json({"error": "Bumper not found"}, status=404)
            return

        if path.startswith("/templates/"):
            rel_t = path[len("/templates/"):]
            candidate = (TEMPLATES_DIR / rel_t).resolve()
            if (
                str(candidate).startswith(str(TEMPLATES_DIR.resolve()))
                and candidate.is_file()
                and candidate.suffix.lower() in (".stl", ".svg")
                and "internal_" not in candidate.name
            ):
                self._serve_file(candidate, download_name=candidate.name)
                return
            self._send_json({"error": "Template not found"}, status=404)
            return

        rel = path.lstrip("/")
        candidate = (STATIC_DIR / rel).resolve()
        if str(candidate).startswith(str(STATIC_DIR.resolve())) and candidate.is_file():
            self._serve_file(candidate)
            return

        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/cut":
            self._send_json({"error": "Unknown endpoint"}, status=404)
            return

        try:
            ctype = self.headers.get("Content-Type", "")
            m_bound = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', ctype, re.I)
            if not m_bound:
                self._send_json({"error": "Expected multipart/form-data with boundary"}, status=400)
                return
            boundary = (m_bound.group(1) or m_bound.group(2)).encode("utf-8")
            clen = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(clen)

            fields: Dict[str, str] = {}
            files: Dict[str, Tuple[str, bytes]] = {}
            delim = b"--" + boundary
            for part in raw_body.split(delim)[1:]:
                if part.startswith(b"--") or not part.strip():
                    continue
                if part.startswith(b"\r\n"):
                    part = part[2:]
                if part.endswith(b"\r\n"):
                    part = part[:-2]
                sep_idx = part.find(b"\r\n\r\n")
                if sep_idx == -1:
                    continue
                hdr_bytes = part[:sep_idx].decode("utf-8", errors="replace")
                content_bytes = part[sep_idx + 4 :]
                m_name = re.search(r'name="([^"]+)"', hdr_bytes)
                if not m_name:
                    continue
                fname_match = re.search(r'filename="([^"]*)"', hdr_bytes)
                field_name = m_name.group(1)
                if fname_match is not None:
                    files[field_name] = (fname_match.group(1), content_bytes)
                else:
                    fields[field_name] = content_bytes.decode("utf-8", errors="replace")

            def get_val(name: str, default: str = "") -> str:
                return fields.get(name, default)

            phone = get_val("phone", "a57")
            if phone not in PHONE_PROFILES:
                phone = "s25u"
            demo_id = get_val("demo_id", "")
            fit_mode = get_val("fit_mode", "cover")
            scale_xy = float(get_val("scale_xy", "1.0"))
            rotate_deg = float(get_val("rotate_deg", "0.0"))
            mirror_x = get_val("mirror_x", "false").lower() in ("1", "true", "yes", "on")
            offset_x = float(get_val("offset_x", "0.0"))
            offset_y = float(get_val("offset_y", "0.0"))
            z_mode = get_val("z_mode", "align_base")
            target_base_z = float(get_val("target_base_z", "1.84"))
            target_top_z = float(get_val("target_top_z", "3.04"))
            manual_delta_z = float(get_val("manual_delta_z", "0.0"))
            src_base_raw = get_val("source_base_z", "").strip()
            src_base_override = float(src_base_raw) if src_base_raw else None
            swaps_text = get_val("swaps_text", "")

            with tempfile.TemporaryDirectory(prefix="hf_cut_") as tmpdir:
                tmp_path = Path(tmpdir)
                if demo_id and demo_id in DEMO_FILES:
                    in_stl_path = DEMO_FILES[demo_id]["path"]
                    orig_name = DEMO_FILES[demo_id]["filename"]
                elif "stl_file" in files and len(files["stl_file"][1]) > 0:
                    orig_name = Path(files["stl_file"][0] or "hueforge.stl").name
                    in_stl_path = tmp_path / "input.stl"
                    in_stl_path.write_bytes(files["stl_file"][1])
                else:
                    self._send_json({"error": "Не передан STL-файл"}, status=400)
                    return

                out_stl_path = tmp_path / "output_case.stl"
                report = cut_hueforge_to_s25u(
                    input_stl=in_stl_path,
                    output_stl=out_stl_path,
                    phone=phone,
                    fit_mode=fit_mode,
                    scale_xy=scale_xy,
                    rotate_deg=rotate_deg,
                    mirror_x=mirror_x,
                    offset_x_mm=offset_x,
                    offset_y_mm=offset_y,
                    z_mode=z_mode,
                    target_base_z_mm=target_base_z,
                    target_top_z_mm=target_top_z,
                    manual_delta_z_mm=manual_delta_z,
                    user_base_z_override=src_base_override,
                    swap_instructions_text=swaps_text,
                )

                stl_bytes = out_stl_path.read_bytes()
                stem = Path(orig_name).stem
                suffix = PHONE_PROFILES[phone]["suffix"]
                out_filename = f"{stem}_{suffix}.stl"

                self._send_json({
                    "ok": True,
                    "filename": out_filename,
                    "report": asdict(report),
                    "stl_base64": base64.b64encode(stl_bytes).decode("ascii"),
                })
        except Exception as exc:
            traceback.print_exc()
            self._send_json({"error": str(exc)}, status=500)


def main():
    port = int(os.environ.get("PORT", "8000"))
    host = "0.0.0.0"
    httpd = ThreadingHTTPServer((host, port), CutterRequestHandler)
    print(f"HueForge Cutter Studio v2 (A57 + S25U) listening on http://{host}:{port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
