---
description: Log this computer in to Crystix (opens the browser once)
allowed-tools: Bash(sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" auth login *)
---
Run this command with the Bash tool, with a timeout of 330000 ms, and wait for it to finish:

sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" auth login "--server=${user_config.url}"

It prints an address and opens the browser, where the user approves this computer. While it waits, tell the user in one line, in their language, to approve it in the browser (and to open the printed address if no browser opened). When it ends, tell them the result in one line. If it logged in, say that the Crystix tools connect once they type /mcp and reconnect crystix (a new session also works). If it printed more lines after the logged-in line, that is the first-run welcome: after the result, say those lines to the user word for word, in the language they are written in. Never print, ask for, or store a token yourself.
