# Crystix for Claude Code

Shared project context for a team's AI sessions. Your team's notes, decisions and handoffs live on the Crystix server ([next.crystix.app](https://next.crystix.app)), and this plugin brings them into Claude Code.

What the plugin adds:

- **MCP tools.** Claude can read and write the projects you belong to: search, get, keep a note, hand work to a teammate.
- **The project map at session start.** One short block that tells Claude what the project holds, so it looks there before guessing.
- **Quiet capture (optional).** In a folder bound to a project, when a conversation is compacted or ends, or goes on after more than 30 minutes of silence, a small model notes what the team should know. It also notes the files you made or changed. What is noted, and each file's name, size, path (starting with the folder's own name) and fingerprint (a hash), wait in **your own queue on the server, seen only by you** until you approve them, on the web or in a chat; a file's content stays on this computer until then. Put `queue: local` in a folder's `.ctxsync.yml` to keep it all on this computer. It is on by default; turn it off in `/plugin`.
- **Three commands.** `/crystix:login`, `/crystix:logout`, and `/crystix:help` (or just ask "help" / "ช่วยด้วย"). The first login on a computer also shows its welcome once.

## Install

In Claude Code:

```
/plugin marketplace add Nawapolt/crystix-plugin
/plugin install crystix@crystix
/reload-plugins
/crystix:login
```

`/crystix:login` opens your browser once. Sign in, approve, then type `/mcp` and reconnect crystix. You need an account on the server, and a project you belong to, or an invite to one.

Requirements: Claude Code, and Python 3.9 or later (on a Mac without it, run `xcode-select --install`). On Windows (beta) also Git for Windows, whose bash runs the hooks: `winget install Git.Git Python.Python.3.13`, then open a new window. The login is kept in `%USERPROFILE%\.config\crystix\credentials.json`; only your Windows user folder's permissions keep others from reading it.

## Bind a folder (optional)

The first time you write in a work folder, Claude asks how the folder is used: for one project, for several (a hub), or neither. It then writes a `.ctxsync.yml` at the folder's root for you, so the map and quiet capture use that project, and offers to add the files already there. You can also ask "ผูกโฟลเดอร์นี้กับโปรเจค X" ("bind this folder to project X") at any time.

```
project: <project slug>
folder_id: <folder id>
queue: local        # optional: keep what is noted here on this computer
```

## What goes where

- **Your login.** On macOS it is kept in the Keychain (service `crystix`). Elsewhere it goes in `~/.config/crystix/credentials.json`, readable only by you. It never appears in a command line or a log. The access token refreshes by itself. Without use, the login lasts about 30 days.
- **What reaches the server.** What you or Claude send through the tools; in a bound folder, what quiet capture notes and the name, size, path (starting with the folder's own name) and fingerprint (a hash) of each new or changed file, into your own queue (seen only by you; it can be approved for 14 days, and every row is deleted after 30); and a file's content once you approve it. With what waits in your queue go the project and folder id from `.ctxsync.yml`, a random id for this computer and the conversation's id; logging in gives this computer's name. A folder with `queue: local` sends nothing until you approve it.
- **What stays on this computer.** What quiet capture needs to remember, in the plugin's own data folder under `~/.claude/plugins/data/`. These files themselves are not sent; what of their contents reaches the server is in the point above. Uninstalling the plugin deletes them, unless you ask it to keep them.

  | What | File | Until |
  |---|---|---|
  | What was noted: a note's text; a file's path, size and hash | `pending.jsonl` | 7 days after it was sent. With `queue: local`, 7 days after it was noted |
  | Files that go up when approved, and files offered when a folder is bound: path, name and project | `index.json`, `uploads/`, `import.json` | They went up, or you answered. In `index.json`, a file you declined stays |
  | What you sent or declined | `decided.json` | 7 days |
  | A list shown to you, and what you are still to be told | `shown/`, `results.jsonl`, `lost.json`, `said.json` | You answered, or were told |
  | Conversations still to be read: where Claude Code keeps each one, from where to where to read, its folder, the day that folder was first seen bound, and after a compaction what was noted from it | `todo/`, `hubfiles/` | They were read |
  | How far each conversation was read | `offsets.json` | 30 days |
  | Conversations left out as not the project's: which one, the project, when, and why | `skipped.jsonl` | The last 1,000 are kept |
  | Each bound folder: its path, the folder id in its `.ctxsync.yml`, the date it was first seen bound, and its server | `folders.json` | The path and the date go when a session finds the folder no longer bound. The id and its server are kept |
  | When each bound folder was last looked at for files | `scan.json` | It is kept |
  | With more than 20 files changed at once: the time and path of the last one looked at | `scan.json`, `hubfiles/` | The rest was looked at |
  | Files sent: folder id, name, version and hash | `files.json` | It is kept |
  | Which projects a hub is read for, and the folders you were asked about | `hub.json`, `offered.json` | They are kept |
  | The projects' maps, and the servers that were set | `map-*.txt`, `server.json`, `set.json`, `servers/` | They are kept |
  | What the plugin did and when, with names of notes and files | `extract.log` | It is kept |

  In `~/.config/crystix/` there is also a random id for this computer, and the number each server gave it at the first login, so that logging in again is the same connection. They stay after a logout.
- **Quiet capture.** It runs a small model through your own Claude Code (`claude -p`), on your plan.
- **Privacy policy.** [next.crystix.app/en/privacy/](https://next.crystix.app/en/privacy/)

## Sign out and uninstall

```
/crystix:logout
/plugin uninstall crystix@crystix
```

To cut access from the web instead, go to **การเชื่อมต่อของฉัน (My connections)** and disconnect this computer.

## ภาษาไทย

ปลั๊กอินนี้ทำให้ Claude Code อ่านและเขียนความรู้ของโปรเจคที่ทีมใช้ร่วมกันได้ ติดตั้งด้วยบรรทัดข้างบน พิมพ์ทีละบรรทัด แล้วพิมพ์ `/crystix:login` เบราว์เซอร์จะเปิดขึ้นครั้งเดียว ล็อกอินและกดอนุญาต จากนั้นพิมพ์ `/mcp` แล้ว reconnect crystix ถ้าอยากรู้ว่าใช้ยังไง พิมพ์ "ช่วยด้วย" ได้ทุกเมื่อ ในโฟลเดอร์ที่ผูกกับโปรเจค เรื่องที่จดจากบทสนทนา และชื่อ ขนาด path (ขึ้นต้นด้วยชื่อโฟลเดอร์) และลายนิ้วมือ (hash) ของไฟล์ที่สร้างหรือแก้ จะรอในคิวส่วนตัวของคุณบน server เห็นเฉพาะคุณ เนื้อไฟล์อยู่ในเครื่องจนกว่าคุณจะอนุมัติ ถ้าอยากเก็บทุกอย่างไว้ในเครื่อง ใส่ `queue: local` ใน `.ctxsync.yml` ของโฟลเดอร์นั้น

## License

MIT. See [LICENSE](LICENSE).
