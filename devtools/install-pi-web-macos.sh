#!/bin/bash
# Install only the current user's Pi Web login item; never change the Pi CLI defaults.
set -euo pipefail
if [[ $(uname -s) != Darwin || $# -lt 1 || $# -gt 3 ]]; then
  echo 'Usage (macOS): devtools/install-pi-web-macos.sh <workspace> [anywhere-cli path] [pi path]' >&2
  exit 2
fi
workspace=$(cd -- "$1" && pwd -P)
cli=${2:-$(command -v anywhere-cli)}
pi=${3:-$(command -v pi)}
[[ $cli == /* && -x $cli && $pi == /* && -x $pi ]] || { echo 'Provide absolute paths to anywhere-cli and pi.' >&2; exit 2; }
"$cli" pi-web --help >/dev/null
label=dev.agentsanywhere.pi-web
uid=$(id -u)
plist="$HOME/Library/LaunchAgents/$label.plist"
logs="$HOME/Library/Logs/Agents Anywhere Pi Web"
if [[ -e $plist ]] || launchctl print "gui/$uid/$label" >/dev/null 2>&1; then
  echo "Pi Web is already installed. To change its settings, first unload it after finishing any local chat." >&2
  exit 2
fi
umask 077
mkdir -p "$HOME/Library/LaunchAgents" "$logs"
/usr/bin/python3 - "$plist" "$label" "$logs" "$workspace" "$cli" "$pi" <<'PY'
import pathlib
import plistlib
import sys

plist, label, logs, workspace, cli, pi = sys.argv[1:]
with pathlib.Path(plist).open('xb') as f:
    plistlib.dump({
        'Label': label,
        'ProgramArguments': [
            '/bin/zsh', '-lic', 'exec "$@"', 'pi-web', cli, 'pi-web',
            '--workspace', workspace, '--executable-path', pi,
        ],
        'WorkingDirectory': workspace,
        'RunAtLoad': True,
        'StandardOutPath': logs + '/stdout.log',
        'StandardErrorPath': logs + '/stderr.log',
    }, f)
PY
launchctl bootstrap "gui/$uid" "$plist"
printf 'Pi Web login item installed. It opens in your browser at launch.\n'
