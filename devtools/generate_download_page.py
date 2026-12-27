#!/usr/bin/env python3
import argparse
import html
import pathlib
import re
from urllib.parse import urlsplit

parser = argparse.ArgumentParser(description="Generate a download page for uploaded platforms only.")
parser.add_argument("version")
parser.add_argument("server_url")
parser.add_argument("output_dir")
parser.add_argument("--platforms", default="mac,win,linux,connector,android")
parser.add_argument("--android-version", help="Published Android version if different from this release")
parser.add_argument("--android-apk-name", help="Published APK basename (defaults to the legacy debug APK name)")
parser.add_argument("--desktop-mirror", help="HTTPS base URL hosting all desktop assets as lowercase agents-anywhere-* filenames")
parser.add_argument("--linux-mirror", help="HTTPS base URL with agents-anywhere-<version>-x86_64.deb and .AppImage")
args = parser.parse_args()
version, server_url, output_dir = args.version, args.server_url, args.output_dir
android_version = args.android_version or version
if not re.fullmatch(r"\d+\.\d+\.\d+", android_version):
    parser.error("--android-version must be a semantic release version (e.g. 2.3.0)")
android_apk_name = args.android_apk_name or f"agents-anywhere-{android_version}-debug.apk"
if pathlib.Path(android_apk_name).name != android_apk_name or not android_apk_name.endswith(".apk"):
    parser.error("--android-apk-name must be an APK basename")
platforms = set(args.platforms.split(","))
if not platforms or not platforms <= {"mac", "win", "linux", "connector", "android"}:
    parser.error("--platforms must be a comma-separated list of mac,win,linux,connector,android")
def mirror_base(value: str, flag: str) -> str:
    mirror = urlsplit(value)
    if mirror.scheme != "https" or not mirror.hostname or mirror.query or mirror.fragment or mirror.username is not None:
        parser.error(f"{flag} must be an HTTPS base URL without credentials, query or fragment")
    return html.escape(value.rstrip("/"), quote=True)


desktop_base = mirror_base(args.desktop_mirror, "--desktop-mirror") if args.desktop_mirror else None
linux_base = mirror_base(args.linux_mirror, "--linux-mirror") if args.linux_mirror else desktop_base
mac_file = f"Agents%20Anywhere-{version}-universal.dmg"
win_file = f"Agents%20Anywhere-{version}-x64.exe"
if desktop_base:
    mac_file = f"{desktop_base}/agents-anywhere-{version}-universal.dmg"
    win_file = f"{desktop_base}/agents-anywhere-{version}-x64.exe"
linux_prefix = f"Agents%20Anywhere-{version}-x86_64"
if linux_base:
    linux_prefix = f"{linux_base}/agents-anywhere-{version}-x86_64"
root = pathlib.Path(__file__).resolve().parents[1]
notes_dir = root / "docs" / "releases"

def markdown_body(path: pathlib.Path) -> str:
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            continue
        if line.startswith("## "):
            lines.append(f"<h3>{html.escape(line[3:])}</h3>")
        elif line.startswith("- "):
            text = html.escape(line[2:].strip())
            text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
            text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
            lines.append(f"<li>{text}</li>")
    return "\n".join(lines)

release_files = sorted(notes_dir.glob("*.md"), key=lambda p: [int(x) for x in re.findall(r"\d+", p.stem)], reverse=True)
current = next((p for p in release_files if p.stem == version), None)
if current is None:
    raise SystemExit(f"missing release notes: {notes_dir / (version + '.md')}")

history = []
for path in release_files:
    release_version = path.stem
    history.append(f'<section class="release"><h2>版本 {html.escape(release_version)}</h2>{markdown_body(path)}</section>')

cards = {
    'mac': f'''<div class="card"><h2>macOS 桌面客户端（Universal）</h2><p>支持 Apple Silicon 与 Intel。</p><a class="btn" href="{mac_file}" download>下载 DMG</a></div>''',
    'win': f'''<div class="card"><h2>Windows 桌面客户端</h2><p>Windows 安装程序。</p><a class="btn" href="{win_file}" download>下载 EXE</a></div>''',
    'linux': f'''<div class="card"><h2>Linux 桌面客户端</h2><p>Ubuntu / Debian 推荐安装包；其他发行版可使用便携版。</p><a class="btn" href="{linux_prefix}.deb" download>下载 DEB</a><a class="btn" href="{linux_prefix}.AppImage" download>下载 AppImage</a></div>''',
    'connector': f'''<div class="card"><h2>Linux 命令行 Connector</h2><p>无桌面或远程 Linux 设备使用。下载后解压并运行 <code>install.sh</code>，再执行 <code>anywhere-cli pair</code>。</p><a class="btn" href="Agents%20Anywhere-Connector-{version}-linux-x86_64.tar.gz" download>下载 Connector</a></div>''',
    'android': f'''<div class="card"><h2>Android 客户端（APK）</h2><p>版本 {android_version}，可直接安装的 APK。</p><a class="btn" href="{html.escape(android_apk_name, quote=True)}" download>下载 APK</a></div>''',
}

page = f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agents Anywhere 下载</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;max-width:52rem;margin:2.5rem auto;padding:0 1.25rem;line-height:1.6;color:#171717}}
h1{{font-size:1.7rem;margin-bottom:.2rem}} h2{{font-size:1.15rem;margin:0 0 .4rem}} h3{{font-size:.95rem;margin:.8rem 0 .2rem}}
.sub,.note{{color:#666}} .card,.release{{border:1px solid #e5e7eb;border-radius:10px;padding:1rem 1.15rem;margin:1rem 0}}
.current{{border-left:4px solid #10b981}} .card p{{color:#666;font-size:.9rem;margin:.2rem 0 .7rem}}
.btn{{display:inline-block;background:#111827;color:#fff;text-decoration:none;padding:.45rem .85rem;border-radius:7px;font-size:.9rem;font-weight:600;margin:.2rem .35rem .2rem 0}}
code{{background:#f3f4f6;padding:.1rem .3rem;border-radius:4px;font-size:.85em}} li{{margin:.15rem 0}}
@media(prefers-color-scheme:dark){{body{{background:#0b0b0c;color:#f3f4f6}}.card,.release{{border-color:#2a2a2e}}.sub,.note,.card p{{color:#aaa}}.btn{{background:#f3f4f6;color:#111827}}code{{background:#1f1f23}}}}
</style></head><body>
<h1>Agents Anywhere 客户端下载</h1><p class="sub">客户端版本 {html.escape(version)} · 服务端 API 保持兼容</p>
<section class="current"><h2>{html.escape(version)} 本次更新</h2>{markdown_body(current)}</section>
{cards["mac"] if "mac" in platforms else ""}
{cards["win"] if "win" in platforms else ""}
{cards["linux"] if "linux" in platforms else ""}
{cards["connector"] if "connector" in platforms else ""}
{cards["android"] if "android" in platforms else ""}
<div class="card"><h2>更新记录</h2><p>查看当前版本和所有历史版本的完整变化。</p><a class="btn" href="CHANGELOG.html">打开 changelog</a> <a class="btn" href="CHANGELOG.md">下载 Markdown</a></div>
<div class="card"><h2>服务端 Web 控制台</h2><a class="btn" href="{html.escape(server_url)}" target="_blank" rel="noreferrer">打开 Web 控制台</a></div>
<p class="note">校验和：<a href="SHA256SUMS.txt">SHA256SUMS.txt</a></p><h2>历史版本</h2>{''.join(history)}</body></html>'''

out = pathlib.Path(output_dir)
out.mkdir(parents=True, exist_ok=True)
(out / "index.html").write_text(page, encoding="utf-8")
changelog = "\n\n".join(path.read_text(encoding="utf-8").strip() for path in release_files) + "\n"
(out / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
changelog_html = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agents Anywhere Changelog</title><style>body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;max-width:52rem;margin:2.5rem auto;padding:0 1.25rem;line-height:1.6}}pre{{white-space:pre-wrap;font-family:inherit}}a{{color:#2563eb}}</style></head><body><p><a href="index.html">返回下载页</a></p><h1>Agents Anywhere Changelog</h1><pre>{html.escape(changelog)}</pre></body></html>'''
(out / "CHANGELOG.html").write_text(changelog_html, encoding="utf-8")
