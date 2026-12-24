#!/bin/bash
# Claude Code SessionStart hook of the Crystix plugin: print the project map so it enters the session.
# It never blocks a session: any failure prints the last cached map, or one line saying there is none, and exits 0.
#
# Claude Code exports each plugin option as CLAUDE_PLUGIN_OPTION_<KEY>, but only once it has been set: an option
# left at its manifest default arrives empty (measured 4 Dec 2026), so the server's default is read from there.
#   CLAUDE_PLUGIN_OPTION_URL      server
#   CLAUDE_PLUGIN_OPTION_PROJECT  project slug for a folder not bound to one, if you are in more than one
#   CLAUDE_PLUGIN_DATA            where the last good map is kept (kept across plugin updates)
#
# The token comes from ctx_auth.py (the login kept in the keychain, refreshed when due), never from an option.
#
# Output is plain text whose first line never starts with "{" (Claude Code drops stdout that looks like broken JSON).
# No usable Python (spec X40 E2): run.sh says how to get one on this OS, and the session goes on.
run="$(dirname "$0")/run.sh"
sh "$run" check || exit 0
# Exit 1: not logged in. Exit 3: logged in, but offline, so no token now (the cached map follows).
token="$(sh "$run" auth token 2>/dev/null)"
auth=$?
cache_dir="${CLAUDE_PLUGIN_DATA:-$HOME/.cache/crystix}"
# Which project (X27): the one the session's folder is bound to (.ctxsync.yml, read by capture.py from the
# hook's JSON on stdin), else the option, else the server's choice (your only project, or a list to pick from).
# With it comes where the maps of the server set are kept: two servers' projects can have the same name. And the folder it
# is bound to, which says whose project it is where two of the user's teams have one of that name.
told="$(sh "$run" capture bound "$cache_dir" 2>/dev/null | tr -d '\r')"
bound="$(printf '%s\n' "$told" | sed -n 1p)"
maps="$(printf '%s\n' "$told" | sed -n 2p)"
folder="$(printf '%s\n' "$told" | sed -n 3p)"
cache_dir="${maps:-$cache_dir}"
project="${bound:-${CLAUDE_PLUGIN_OPTION_PROJECT:-}}"
cache="$cache_dir/map-$(printf '%s' "${project:-default}" | tr / +).txt"  # as map_file in capture.py
# Kept apart, as elsewhere_file in capture.py: the server's word that this very folder is bound to another project of that name.
# The project's other folders go on by its map.
elsewhere="${folder:+${cache%.txt}@${folder:0:100}.txt}"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

manifest="$(dirname "$0")/../.claude-plugin/plugin.json"
url="${CLAUDE_PLUGIN_OPTION_URL:-$(sed -n 's/^ *"default": *"\(http[^"]*\)".*/\1/p' "$manifest" 2>/dev/null | head -n 1)}"
# Spec X38 B: this plugin's version, so the map can say when a newer one is out. Empty when unreadable: no header.
ver="$(sed -n 's/^ *"version": *"\([0-9.]*\)".*/\1/p' "$manifest" 2>/dev/null | head -n 1)"
# The token goes to curl on stdin as a header file, never on the command line where `ps` would show it.
fetch() {
  { printf 'Authorization: Bearer %s\n' "$token"; [ -n "$ver" ] && printf 'X-Ctxsync-Plugin: %s\n' "$ver"; } |
    curl -sS --max-time 5 -H @- -o "$tmp" -w '%{http_code}' "${url%/}/map${project:+?project=$project${folder:+&folder_id=$folder}}" 2>/dev/null
}
if [ -n "$token" ]; then
  code="$(fetch)"
  # 401 to an unexpired token: it was revoked (on the web). One forced refresh; refused too forgets the login.
  if [ "$code" = "401" ]; then
    token="$(printf '%s' "$token" | sh "$run" auth token --refused 2>/dev/null)"
    auth=$?
    [ -n "$token" ] && code="$(fetch)"
  fi
  # A captive portal or proxy can answer 200 with its own page: only a body that starts like a map replaces the cache.
  if [ "$code" = "200" ] && head -n 1 "$tmp" | grep -q '^# แผนที่ Crystix'; then
    # The news line, the catch-up line and the setup line are acted on once (spec X38 B, A; X40 C3): the cache, shown
    # again when a fetch fails, keeps the map without them, so an offline session does not ask the setup again.
    if [ -n "$elsewhere" ]; then
      if grep -qx 'folder: elsewhere' "$tmp"; then cache="$elsewhere"; else rm -f "$elsewhere"; fi
    fi
    mkdir -p "$cache_dir" && grep -v -e '^มีอะไรใหม่ (' -e '^ตั้งแต่ครั้งก่อน:' -e '^ตั้งค่า:' "$tmp" > "$cache" 2>/dev/null
    cat "$tmp"
    exit 0
  fi
fi

# Still 401 after a refresh that worked: the login itself is refused, which no retry or network fixes.
refused=
if [ -n "$token" ] && [ "$code" = "401" ]; then
  refused=1
  echo "The Crystix server still refuses this computer's login after renewing it (HTTP 401): the account may no longer be a member of this project or organization. Tell the user to type /crystix:login once; if the map is still refused after that, to ask the project's owner. In Thai, say: \"server ของ Crystix ยังไม่รับการเข้าสู่ระบบของเครื่องนี้แม้ต่ออายุแล้ว บัญชีนี้อาจไม่ได้เป็นสมาชิกของโปรเจคหรือองค์กรนี้แล้ว ลองพิมพ์ /crystix:login หนึ่งครั้ง ถ้ายังไม่ได้ ให้ถามเจ้าของโปรเจค\" Speak to the user in their own language; in Thai, use the Thai words given here."
fi
if [ -z "$token" ] && [ "$auth" != 3 ]; then
  echo "This computer is not logged in to Crystix, so the map and the Crystix tools are not available. Tell the user to type /crystix:login (it opens the browser once), then /mcp and reconnect crystix. In Thai, say: \"เครื่องนี้ยังไม่ได้เข้าสู่ระบบ Crystix พิมพ์ /crystix:login (เปิดเบราว์เซอร์ครั้งเดียว) แล้วพิมพ์ /mcp เพื่อเชื่อมต่อใหม่\" Speak to the user in their own language; in Thai, use the Thai words given here."
fi

[ -s "$elsewhere" ] && cache="$elsewhere"
if [ -s "$cache" ]; then
  echo "(Crystix map from the cache of $(date -r "$cache" '+%Y-%m-%d %H:%M'): fetching it failed, so it may be out of date)"
  cat "$cache"
else
  if [ -n "$refused" ]; then  # get_project_context uses the same refused login: do not send the AI to it
    echo "The Crystix map is not available, and there is no cache."
  elif [ -n "$bound" ]; then
    echo "The Crystix map of project \`$bound\` (named in this folder's .ctxsync.yml) is not available: fetching it failed and there is no cache. If the user is not a member of that project, or the name is wrong, .ctxsync.yml needs fixing. Use the tool get_project_context meanwhile."
  else
    echo "The Crystix map is not available: fetching it failed and there is no cache. Use the tool get_project_context instead."
  fi
fi
exit 0
