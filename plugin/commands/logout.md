---
description: Log this computer out of Crystix
allowed-tools: Bash(sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" auth logout *)
---
Run this command with the Bash tool:

sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" auth logout "--server=${user_config.url}"

Then tell the user the result in one line, in their language.
