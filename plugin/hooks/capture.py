#!/usr/bin/env python3
"""The local capture queue (spec X22) and the extractor that fills it when a session ends (X23).

Run as `capture.py <command> <data dir> [session id]` (the session id only for `list`). The data dir is always an argument: hooks get
CLAUDE_PLUGIN_DATA in their environment, but a skill's shell command does not, so the skill passes the
text Claude Code substitutes for ${CLAUDE_PLUGIN_DATA} (measured 5 Dec 2026, CLI 2.1.336).

Nothing is captured outside a folder bound to a project by a `.ctxsync.yml` (project + folder_id)
in it or above it, or a hub folder (`hub: true`, spec X34): one folder used for the work of several projects,
where each conversation is gated and read once per project the user chose, with the prompts measured for
one project, word for word. Nothing leaves the machine here: items wait in <data dir>/pending.jsonl until the
user approves them with /crystix:pending, which sends them with submit_batch.

The queue is kept by hooks, never by the AI running a command: a skill's allowed-tools only last
the turn it was invoked in, and the user answers in the next one (measured), so a command run then
would ask for permission every time.

  precompact    (PreCompact) print instructions that make the summary end with a shareable section
  postcompact   (PostCompact) read that section from compact_summary and add its lines to the queue
  sessionstart  (SessionStart) say the folder is bound, and how many items other sessions left
  list          (the skill) the queue, numbered; remembers what it showed to this session, so the
                session's next prompt can be read against it
  prompt        (UserPromptSubmit) the first prompt after a list, read once: if it answers the list,
                drop what was not chosen and tell the AI which items to send. The first one after a silence of
                IDLE_MINUTES: what came before it is noted as at the session's end
  posttool      (PostToolUse on submit_batch) drop the items the server took, already had, or refused
  sessionend    (SessionEnd, also on /clear) note the transcript as a job and start the extractor
  extract       (the extractor, detached) for each job, send the part of the transcript not read yet
                to a small model with `claude -p` and queue what it lists
  scan          (detached at session end; inline at session start) queue the files in the bound folder
                made or changed since the folder was last scanned (X24)
  upload        (detached, after the user chose files) convert each file and attach it on the server

Files: the folder is scanned rather than watched through PostToolUse, which sees only files the AI
writes with Write or Edit, not a .docx a script made or one the user saved from Word. Each folder
keeps the time it was last scanned, so a session that never ended (a machine that died) loses
nothing: the next session start in that folder scans it. Uploads are done here, not by the AI: the
token is reached by the hooks (ctx_auth) and not by a skill's shell, and converted text up to 500KB would
otherwise pass through the AI's context.

The extractor runs with `--setting-sources ""`: it then loads no user plugin or hook, so it cannot
start itself again (measured). A plugin's SessionEnd hook gets 1.5 seconds, so the work is detached;
a detached worker outlives the session (measured). A job that fails stays and is retried by the next
session start, at most MAX_ATTEMPTS times.
"""
import contextlib
import convert
import ctx_auth
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from datetime import date, datetime
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Everything a non-developer may want to change is here.
BIND_FILE = '.ctxsync.yml'
HEADING = '## crystix: แชร์ได้'
TYPES = ('decision', 'action_item', 'fact', 'open_question', 'status_change')
MAX_ITEMS = 10
KEEP_DAYS = 7
ANSWER_MINUTES = 30  # an answer typed later than this after the list is not read
# The answers to the list, as the user types them, in Thai or English, any case. Numbers may be separated
# by commas or spaces, and a polite ending or punctuation may follow (`ส่งหมดครับ`, `send all, thanks`).
# Read by a hook, not the AI: only what the user typed can choose what leaves the machine (X22).
POLITE = r'(?:\s|[.!,]|ครับ|ค่ะ|คะ|ค่า|นะ|จ้า|จ้ะ|(?<![a-z0-9_-])(?:please|thanks|thank you))*'  # not the end of a slug
ALL = r'(?:ส่งหมด|send all)'
ALL_BUT = r'(?:ส่งหมด\s*ยกเว้น|send all (?:but|except))\s*([\d,\s]+)'
# `ส่ง 2 ไป acme` / `send 2 to acme`: those items go to another project of the user's; the rest stay queued.
SOME = r'(?:ส่ง|send)\s*([\d,\s]+?)(?:\s*(?:ไป(?:ที่)?\s*|(?<![a-z])to\s+)([a-z][a-z0-9_-]*))?'  # `to` a word: not `tomorrow`
NONE = r'(?:ไม่ต้อง(?:ส่ง)?|none|nothing|send none|don\'t send)'  # not a bare "no": too often the answer to something else
# Plain words for the same answers (re-design PR 17, F-26): `ส่งอันแรกกับอันที่สาม`, `ส่งทั้งหมดยกเว้นข้อสอง`,
# `send the first and last`. They are turned into the forms above, which still must match the whole message.
# A number word counts only after อัน/ข้อ/ชิ้น/รายการ, so `ส่งสามชิ้นพรุ่งนี้` stays a sentence about something else; an
# English one only after `the` (`send first` may answer something else); `พอ`/`แค่นั้น` only right after a number
# (`ไม่ต้องส่งแค่นั้น` is not `ไม่ต้องส่ง`). No `หนึ่ง`: `อันหนึ่ง` is "one of them", not the first.
PICK = r'(?:อัน|ข้อ|ชิ้น|รายการ)\s*(?:ที่)?\s*'
NUMBER_WORDS = {'แรก': 1, 'สอง': 2, 'สาม': 3, 'สี่': 4, 'ห้า': 5, 'หก': 6, 'เจ็ด': 7, 'แปด': 8, 'เก้า': 9, 'สิบ': 10,
                'first': 1, 'second': 2, 'third': 3, 'fourth': 4, 'fifth': 5, 'sixth': 6, 'seventh': 7, 'eighth': 8,
                'ninth': 9, 'tenth': 10}
LAST_WORDS = ('สุดท้าย', 'last')
EVERY = r'(?:ทั้งหมด|ทุก(?:อัน|ข้อ|ชิ้น|รายการ))'  # `ส่งทั้งหมด` is `ส่งหมด`
AND = r'(?:กับ|และ|แล้วก็|and)'  # read only between two numbers
# A send result that ends the item's wait: taken, already on the server, or refused for its content.
DONE_RESULTS = ('exists', 'secret', 'invalid')
# The extractor (X23). A stretch shorter than MIN_CHARS of conversation text is not sent: it waits for what is said next.
EXTRACT_MODEL = 'haiku'
MIN_CHARS = 1000
MAX_CHARS = 120_000  # only the end of a longer conversation is read (about 45k tokens of Thai)
EXTRACT_SECONDS = 300  # longer than Claude Code's own retries with no network or a busy API: 183 s, then it says why (measured, CLI 2.1.357)
SETTLE_SECONDS = 3  # the transcript is written after the hook fires; wait until it stops growing
MAX_ATTEMPTS = 3
# The session gate (spec X30): one short call reads only the user's messages and says whether the
# session is the bound project's work. Measured on 100 real sessions x 4 runs and 150 made-up ones x 3
# (5 Dec 2026): personal items 7 -> 0 and 21 -> 1-2, good items lost 2.2-3.6% (see CLAUDE.md). Longer user text is cut
# to its first and last GATE_CHARS / 2, as measured.
GATE_CHARS = 40_000
SKIPPED_KEEP = 1000  # lines kept in skipped.jsonl, one for a conversation and a project
SKIPPED_SHOW_DAYS = 7  # the queue list names sessions the gate skipped this recently
# Files in a bound folder (X24).
FILE_TYPES = ('.docx', '.pptx', '.xlsx', '.pdf', '.md', '.csv', '.txt')
MAX_FILE_BYTES = 25 * 1024 * 1024  # the server's limit
MAX_FILES_PER_SCAN = 20
FILE_NAME_MAX = 255  # as src/core/config.ts
MAX_WALK = 20_000  # entries looked at in one scan; a folder bigger than this is not a project folder
SKIP_DIRS = ('node_modules', '__pycache__')  # and every folder whose name starts with a dot
# Sessions that ended without SessionEnd (a machine that died): their transcripts, unread past their
# offset, are handed to the extractor by the next session start in the same folder.
SWEEP_HOURS = 7 * 24
IDLE_MINUTES = 30  # a transcript written to more recently than this may be a session still open; a silence longer than this ends a stretch of work
MAX_SWEEP = 3
NAME_CHARS, NAMES = 40, 5  # of a conversation's first words, and how many things one line names
UNNAMED = 'a conversation'  # gone, or its words cannot be read
SERVER = ctx_auth.SERVER
USER_AGENT = 'crystix-plugin'  # Cloudflare refuses Python's own (error 1010, measured 5 Dec 2026)
CALL_SECONDS = 60
NEVER = -1  # the offset of a session held with capture off
# And of one held at its start by the role alone, which may have changed since the map was kept: the same number, to an earlier
# version too, but the session's end asks today's map (Queue.role_again).
HELD = float(NEVER)
# Hub folders (X34): one folder, the user's projects. Measured 6 Dec 2026 on 100 real sessions read for two
# projects each: the gate cannot tell two projects run by the same people apart, and the same facts were queued
# for both; keeping only the project with the most lines from a session took the wrong ones from 10.1% to 6.5%.
HUB_MAX_PROJECTS = 10  # projects read per conversation; each costs one gate call and maybe one extractor call
MAP_FRESH_HOURS = 24  # a project's map (its `about:` line, for the gate) older than this is fetched again
HUB_KEEP = r'(ไม่|don\'t |do not )?(?:เก็บ|capture)(\s*)(\S.*)'  # เก็บ acme / ไม่เก็บ docs / เก็บ เมนูประจำฤดู
OFFSET_KEEP_DAYS = 30  # how long a session's read offset is kept, for a session resumed much later
# Each line names whose it is, and the code drops what belongs elsewhere (X28): asked to leave another
# project's matters out, Haiku listed them anyway in 5 runs of 6, marked unsure; asked to name the
# project, it named it right in 8 of 8 (measured 5 Dec 2026).
UNKNOWN = {'', 'unknown', 'none', 'n a', 'na', 'unsure', 'not stated', 'ไม่ระบุ', 'ไม่ทราบ', 'ไม่รู้', 'ไม่ชัด', 'ไม่แน่ใจ'}
WHOSE = ("<whose> is the project or client the line is about: exactly '{project}' when it is that project's "
         "work, the name the conversation uses when it is another project or client, or '?' when the "
         "conversation does not say.")
# What is not the team's (X28, PR #31): one folder holds many kinds of conversation, and a prompt that opened with
# "the folder belongs to X" got X written on 76% of the wrong lines (100 real sessions, 5 Dec 2026).
SCOPE = (
    " The folder is bound to '{project}', but people use one folder for many things: most of what is said in "
    "it is not '{project}' work. A line is '{project}' only when it is about that project's own work (its "
    "deliverables, its people, its decisions, its dates). Any other client, organisation or project the "
    "conversation names is another project: write its name as <whose>. The work decides whose it is, not "
    "the people: work for another client by the same people, or a document of another project that "
    "mentions '{project}', is that other project's. If the conversation is mainly about something else, list nothing unless '{project}' work was "
    "itself done or decided in it; a passing mention or a reminder is not. Never list: the user's personal "
    "life (money, personal finances, investments, purchases, what the user pays for tools or services: "
    "subscriptions, plans, fees, refunds, even for '{project}' work; health, legal cases, accidents, family, "
    "feelings); the working process of the user and the AI (the AI itself, its notes, memory, knowledge "
    "base, task lists and reminders about them, files and folders, artifacts, other AI sessions, the steps "
    "of writing, running, fixing or checking code and scripts, triggers, git, branches, pull requests, commits, previews, merges, tests, code review, servers, "
    "ports, hosting, deploys, plans and accounts of tools, hooks, prompts, transcripts, context-sync and "
    "its queue), unless building that tool is '{project}' work; secrets (passwords, keys, tokens, card, "
    "bank or ID numbers); anything the user called private. "
    f"Nothing is a normal answer, and most conversations have nothing or a few lines: never add lines to "
    f"reach {MAX_ITEMS}, and never write a line to say there is nothing."
)
EXTRACT_PROMPT = (
    "You read a conversation between a user and an AI assistant. List only what the team of the project "
    "'{project}' should know from it. Output only lines of the form "
    f"'- <type> | <title> | <one line> | <whose>'. <type> is one of {', '.join(TYPES)}. " + WHOSE +
    f" At most {MAX_ITEMS} lines about '{{project}}' or '?'; lines about others do not count. "
    "If there is nothing, output nothing." + SCOPE + " Write in the conversation's language."
)
ALREADY_NOTED = ' Already noted from this conversation, do not list again: {titles}.'
# Word for word as measured (spec X30): changing it a little changed the results of a whole run.
GATE_PROMPT = (
    "You decide whether a conversation between a user and an AI assistant should be mined for notes for the team "
    "of the project '{p}'. The project: {profile}. You see only the user's messages. Answer on the first line with one word: "
    "ON if the conversation is mainly '{p}' work; MIXED if real '{p}' work is done or decided in it and it also covers other things; "
    "OFF if no '{p}' work is done or decided in it, for example it is about the user's private life (money, investing, trading, "
    "health, legal matters, family, feelings), about another project or client, or about the AI's own tools and setup. "
    "A passing mention of '{p}' is not work. Then one short line with the reason.")
INSTRUCTION = (
    f"At the very end of the summary, add a section headed exactly '{HEADING}'. Under it, one line per "
    "thing a project team should know from this conversation: '- <type> | <title> | <one line> | <whose>'. "
    f"<type> is one of {', '.join(TYPES)}. " + WHOSE +
    f" At most {MAX_ITEMS} lines about '{{project}}' or '?'; lines about others do not count. If there is nothing, write the "
    "heading with no lines." + SCOPE
)
# What the hooks tell the AI is in English, for whatever language the team speaks; the AI answers the user
# in theirs (X27). What it should say to a Thai speaker comes with it in fixed Thai words, the web's, so it is
# not translated afresh each time (re-design PR 17, F-25).
REPLY = ' Speak to the user in their own language; in Thai, use the Thai words given here.'
SAY = ' In Thai, say: "{}"'
# What `list` prints (the queue the skill pending shows) and the upload results, word for word.
LIST_EMPTY = 'คิวของโปรเจค {project} ว่าง'
LIST_UNSENT = 'มี {n} เรื่องที่จดไว้ในเครื่องนี้ยังไปไม่ถึงคิวบนเว็บ ({why}): {names} เก็บไว้ครบ จะส่งเองเมื่อส่งได้'
LIST_HEAD = 'คิวของโปรเจค {project}: {n} ชิ้น'
LIST_UNSURE = ' (อาจไม่ใช่งานของโปรเจค {project})'
LIST_UNBOUND = 'โฟลเดอร์นี้ยังไม่ผูกกับโปรเจค (ไม่มี {bind} ที่นี่หรือในโฟลเดอร์ที่ครอบอยู่) จึงไม่มีคิว'
LIST_SKIPPED = 'ใน {days} วันที่ผ่านมา มี {n} บทสนทนาที่ไม่ได้เข้าคิว เพราะดูไม่ใช่งานของโปรเจค {project}'
# The gate's reason, in whatever language it wrote it: a line of its own, for the AI to say in the user's language.
LIST_SKIPPED_REASON = "(The gate's latest reason; say it in the user's language: {reason})"
LIST_HUB_EMPTY = 'คิวของโฟลเดอร์รวมนี้ว่าง (อ่านให้โปรเจค: {on})'
LIST_HUB_NONE = 'ยังไม่มี'
LIST_ELSEWHERE = 'รอส่งไป {theirs} อีก {n} เรื่อง: {names} (ตอนนี้ปลั๊กอินตั้งไว้ที่ {ours}) ถ้าไม่เอาแล้วพิมพ์ ทิ้งของที่รอ {theirs}'
LIST_HUB_HEAD = 'คิวของโฟลเดอร์รวมนี้: {n} ชิ้น แยกตามโปรเจค\n(Show them grouped the same way.)'
SENT, NOT_SENT = 'ส่งแล้ว', 'ส่งไม่สำเร็จ'
# Told a bound folder was archived, the AI wrote to the project's root instead, unasked (X26, 5 Dec 2026).
GONE = (' If a write to a folder_id answers not_found, that folder was archived or removed: stop and tell the user '
        '(for the bound folder, `.ctxsync.yml` needs another folder_id). Never write to another folder instead.')
BOUND_LINE = (
    'This folder is bound to the Crystix project `{project}` (folder_id `{folder_id}`). When the user ends '
    'the work ("พอแค่นี้", "ปิดงาน", "wrap up", or the like), offer once a numbered list of what the team should '
    'know from this conversation, as the skill crystix says under "A folder bound to a project". If nothing '
    'is worth sharing, say nothing.' + GONE + REPLY
)
BOUND_ELSEWHERE_LINE = (
    'This folder\'s .ctxsync.yml names the Crystix project `{project}`, with a folder_id (`{folder_id}`) that is not in it on this '
    'server: it was bound on another site, or to another project of that name. Nothing is noted here, and nothing can be sent to that '
    'folder_id: offer no list at the end of the work. To use this folder with a project here, bind it again once the user says so.'
    + SAY.format('โฟลเดอร์นี้ผูกไว้กับเว็บอื่นหรือโปรเจคอื่น ตอนนี้ไม่มีอะไรถูกจดจากที่นี่ ถ้าจะใช้กับโปรเจคบนเว็บนี้ ให้บอกว่าผูกกับโปรเจคไหน') + REPLY
)
PENDING_LINE = (
    'Waiting from earlier sessions: {n} items ({kinds}). Ask the user once, at a natural pause, whether to send '
    'them, then use /crystix:pending.' + SAY.format('มีของค้างจาก session ก่อน {n} ชิ้น จะส่งให้ทีมไหม') + REPLY
)
SEND_LINE = (
    'The user answered the Crystix queue: {dropped} items were dropped from it. Send these {n} items with '
    'submit_batch (each item\'s own source; one call per session_id and source). An item with a `project` goes '
    'to that project instead: get its root folder with get_project_context(project) and use that folder_id; if that project cannot be '
    'found, send those items nowhere else: tell the user the name was not found and they stay queued. Do '
    'not remove anything yourself: a hook removes what was sent.' + GONE + REPLY + '\nSEND_JSON {json}'
)
OFF_LINE = ('The user has turned quiet capture off ({how}), so nothing is noted from this '
            'session on its own. Keeping things on request, the end-of-work offer and the waiting queue still '
            'work. It is turned back on {where}.' + REPLY)
OFF_OPTION = {'how': "the plugin's capture option", 'where': 'in /plugin'}
OFF_FOLDER = {'how': f'`extract: off` in this folder\'s {BIND_FILE}', 'where': 'by taking that line out'}
FILES_LINE = ('The user chose {n} files to send: a hook is converting and uploading them in the background. Call '
              'no tool. The result comes at the next session start. Tell the user briefly.'
              + SAY.format('กำลังส่งไฟล์ {n} ไฟล์อยู่เบื้องหลัง ผลจะแจ้งตอนเปิด session ครั้งถัดไป') + REPLY)
FILES_ELSEWHERE_LINE = ('{n} of the chosen items are files: a file goes only to the project it was queued for, so '
                        'they stay in the queue. Tell the user briefly.'
                        + SAY.format('{n} ชิ้นเป็นไฟล์ ไฟล์ส่งได้เฉพาะโปรเจคที่เข้าคิวไว้ จึงยังอยู่ในคิว') + REPLY)
TALKS_LINE = ('{n} conversations could not be read for the team queue yet ({why}). They are kept, and are tried again a few at a time '
              'when a session starts or ends. Tell the user briefly, once.'
              + SAY.format('มี {n} บทสนทนายังไม่ได้อ่านเพื่อจดให้ทีม ({why}) ยังเก็บไว้ และจะลองใหม่ให้เองทีละไม่กี่เรื่อง') + REPLY)
LOST_TALKS_LINE = ('{n} conversations were not read for the team queue, and are not tried again: {what}. The plugin deletes no '
                   'conversation. Tell the user briefly, once.'
                   + SAY.format('เลิกอ่าน {n} บทสนทนาเพื่อจดให้ทีมแล้ว: {what} ปลั๊กอินไม่ได้ลบตัวบทสนทนา') + REPLY)
# What waits for another server is the user's to send or to throw away, in their own typed words: the prompt hook reads DROP_ANSWER.
DROP_ANSWER = r'(?:ทิ้งของที่รอ|throw away what waits for)\s+(?:https?://)?(\S+?)/?'
DROP_HOW = ('To throw them away instead, the user types `ทิ้งของที่รอ {theirs}` or `throw away what waits for {theirs}`: a hook reads '
            'it. Never remove anything yourself.')
ELSEWHERE_LINE = ('{n} things noted on this computer wait for {theirs}, and the plugin is set to {ours} now. They are kept for as long as '
                  'it takes, and go once its server is set back to {theirs} in /plugin. ' + DROP_HOW + ' Tell the user briefly, once.'
                  + SAY.format('มี {n} เรื่องที่จดไว้ในเครื่องนี้รอส่งไป {theirs} แต่ตอนนี้ปลั๊กอินตั้งไว้ที่ {ours} ยังเก็บไว้ครบ จะส่งเมื่อตั้งกลับใน /plugin '
                               'ถ้าไม่เอาแล้วพิมพ์ ทิ้งของที่รอ {theirs}') + REPLY)
DROPPED_LINE = ('The user threw away the {n} things that waited on this computer for {theirs}. Files and conversations themselves were not '
                'touched. Tell the user briefly; call no tool.'
                + SAY.format('ทิ้ง {n} เรื่องที่รอส่งไป {theirs} แล้ว ตัวไฟล์กับบทสนทนายังอยู่เหมือนเดิม') + REPLY)
STUCK_LINE = ('{n} items noted for the team queue could not be sent to the server for over a day ({why}). They are kept '
              'and sent once it can be reached. Tell the user briefly, once.' + SAY.format('มี {n} เรื่องยังส่งเข้าคิวไม่ได้ ({why})') + REPLY)
LOST_LINE = ('{n} items noted for the team queue were not sent, and are out of the queue on this computer: {what}. A file itself is '
             'still where it was. Tell the user briefly, once.'
             + SAY.format('ส่งเข้าคิวไม่ได้ {n} เรื่อง และเอาออกจากคิวในเครื่องนี้แล้ว: {what} ส่วนตัวไฟล์ยังอยู่ที่เดิม') + REPLY)
SERVER_QUEUE_LINE = ('This folder sends what is noted to the team queue on the server: list it with the review_queue tool '
                     '(project={project}) and send what the user chooses with review_queue send.')
RESULTS_LINE = ('Results of the last Crystix file uploads: {lines}. A file that was not sent is still where it was, and is not tried again. '
                'Tell the user briefly, once.'
                + SAY.format('ผลส่งไฟล์รอบก่อน: {lines}') + REPLY)
NONE_LINE = ('The user answered the Crystix queue: send nothing. All {dropped} items were dropped. Tell the '
             'user briefly; call no tool.' + SAY.format('ไม่ส่งอะไร เอาออกจากคิวแล้ว {dropped} ชิ้น') + REPLY)
# Spec X40 C1 C2: setting up a folder in the chat. The AI runs the bind command the hook prints; it never writes the file.
BIND_OFFER_LINE = (
    'This folder ({root}) is not set up for Crystix, and the user can add to these projects: {names}. Before '
    'answering, ask once, briefly, how this folder is used: (1) for the work of one project (which one), (2) for the '
    'work of several projects (a hub), or (3) leave it as it is. If the Crystix map has a `ตั้งค่า:` line, ask '
    'this first and its questions after, one at a time. Then run the answer with the Bash tool, exactly: (1) `{cmd} '
    '<project slug>`, (2) `{cmd} --hub`, (3) `{cmd} --none` (in PowerShell put `& ` before it), and do what it '
    'prints. Never write .ctxsync.yml yourself. This is asked once for this folder.'
    + SAY.format('โฟลเดอร์นี้ใช้ทำอะไร: (1) งานของโปรเจคเดียว บอกชื่อโปรเจค (2) งานของหลายโปรเจค (3) ไม่ต้องผูก') + REPLY
)
BOUND_NEW_LINE = 'The folder {root} is now bound to the Crystix project {project}. Tell the user in one or two lines: {where}'
BOUND_SERVER = ('From now on what is noted from conversations here, and the files made or changed here, wait in the '
                'user\'s own queue on the server, seen only by them until they approve it. `queue: local` in .ctxsync.yml '
                'keeps them on this computer instead.' + SAY.format(
                    'ผูกโฟลเดอร์นี้กับ {project} แล้ว ต่อจากนี้เรื่องที่จดจากบทสนทนาและไฟล์ที่สร้างหรือแก้ในโฟลเดอร์นี้จะรอในคิว'
                    'ส่วนตัวบน server เห็นเฉพาะคุณจนกว่าจะอนุมัติ') + REPLY)
BOUND_LOCAL = ('What is noted here stays on this computer until the user approves it.'
               + SAY.format('ผูกโฟลเดอร์นี้กับ {project} แล้ว เรื่องที่จดไว้จะอยู่ในเครื่องนี้จนกว่าคุณจะอนุมัติ') + REPLY)
HUB_NEW_LINE = ('The folder {root} is now a Crystix hub: from the next session, the session start asks which '
                'projects its conversations are read for. Tell the user briefly.'
                + SAY.format('ตั้งโฟลเดอร์นี้เป็นที่ทำงานของหลายโปรเจคแล้ว session หน้าจะถามว่าให้อ่านบทสนทนาให้โปรเจคไหน') + REPLY)
NOT_BOUND_LINE = 'This folder stays as it is; Crystix does not ask about it again. Go on with the user\'s message.'
SETUP_ASK_LINE = 'The project map has this setup line; ask its questions now, one at a time, and follow it: {line}'
IMPORT_ASK_LINE = (
    'Files already in this folder were not added by themselves. After the setup questions, ask once whether to add '
    'any of them to the project now; the user answers with numbers or "all". Then run `{cmd} <numbers, or all>` (in '
    'PowerShell put `& ` before it) and do what it prints. If they want none, run nothing.'
    + SAY.format('มีไฟล์เดิมในโฟลเดอร์นี้ {n} ไฟล์ จะนำเข้าโปรเจคตอนนี้ไหม ตอบเป็นเลข หรือ "ทั้งหมด"') + REPLY
)
IMPORT_LINE = ('{n} files are being converted and uploaded to the project in the background; their results are said '
               'at the next session start, and a file holding a secret is refused. Tell the user briefly.'
               + SAY.format('กำลังแปลงและอัปโหลด {n} ไฟล์อยู่เบื้องหลัง ผลจะบอกตอนเริ่ม session หน้า') + REPLY)
BIND_REFUSED = {
    'usage': 'usage: bind <data dir> <folder> (<project slug> [folder_id] | --hub | --none) [--local] [--replace]',
    'home': 'the home folder, or a folder above it, is never bound: ask the user for their work folder',
    'login': 'the server does not take this computer\'s login: tell the user to type /crystix:login, then run this '
             'again; if it is refused after that, the account may no longer be in the organization: ask the project\'s owner',
    'member': 'the user is not a member of a project with that slug: ask them which project, from the map',
    'offline': 'the server could not be reached: try again in a moment',
    'root': 'the project map names no root folder: give a folder_id after the slug',
    'import': 'no list of files for this folder: run bind first',
    'picks': 'answer with the numbers in the list, or all',
}
BIND_REPLACES = ('this folder is already bound to {was}, and this would replace that in .ctxsync.yml: nothing is noted for it from here any '
                 'more, and another plugin or site that goes by the file stops working in this folder. Nothing was changed. Ask the user '
                 'whether to replace it; only if they say yes, run this again with --replace at the end.'
                 + SAY.format('โฟลเดอร์นี้ผูกอยู่แล้ว ถ้าผูกใหม่ ของเดิมจะใช้กับโฟลเดอร์นี้ไม่ได้อีก จะเปลี่ยนไหม') + REPLY)
BIND_SAME_NAME = ('the user is in more than one team with a project of that name: ask them which, then run this again with one of '
                  'these in place of the slug: {names}')
HUB_LINE = (
    'This folder is a Crystix hub: when a conversation here ends, or goes on after a long silence, what is new in it is read once '
    'for each project the user chose, and what each project\'s team should know waits in the queue until the user approves it. Read for: '
    '{on}. Not read for: {off}. The user changes this by typing `เก็บ <project>` / `capture <project>` or '
    '`ไม่เก็บ <project>` / `don\'t capture <project>`; a hook reads it.' + REPLY
)
HUB_ASK_LINE = (
    'Ask the user once, at a natural pause, whether conversations in this folder should be read for these '
    'Crystix projects: {names}. They answer by typing `เก็บ <project>`, `เก็บทั้งหมด` / `capture all`, or '
    '`ไม่เก็บ <project>`; a hook reads that. Change nothing yourself.' + REPLY
)
HUB_SET_LINE = ('A hook recorded it: conversations in this folder are now {state} for {names}. Tell the user in one '
                'line; call no tool.' + SAY.format('บันทึกแล้ว: บทสนทนาในโฟลเดอร์นี้{th_state}ให้โปรเจค {names}') + REPLY)
HUB_UNKNOWN_LINE = ('If the user\'s message says which project the conversations of this folder are read for: nothing was changed. The projects here: '
                    '{names}. Tell them to type `เก็บ` or `ไม่เก็บ`, a space, and the short name in backquotes. If it says something else, leave this line out.' + REPLY)
UNREAD_LINE = (
    'A Crystix queue list was shown in this session, and the hook could not read this message as an answer '
    'to it. If the user meant to answer it, do not send anything yourself: tell them, in their language, the '
    'words to type for what they want: `ส่งหมด` / `send all`, `ส่ง 1,3` or `ส่งอันแรกกับอันที่สาม` / `send 1,3` or '
    '`send the first and third`, `ส่งหมด ยกเว้น 2` / `send all but 2`, `ส่ง 2 ไป <project>` / `send 2 to <project>`, '
    '`ไม่ต้อง` / `none`. The list stands for their '
    'next message only. '
    'If the message is about something else, do not mention the queue.'
)


def binding(cwd):
    """The project and folder this directory is bound to, from the nearest .ctxsync.yml, or None."""
    here = Path(cwd).resolve()
    for d in (here, *here.parents):
        f = d / BIND_FILE
        if f.is_file():
            kv = {}
            # A line added from Windows PowerShell is UTF-16, alone or behind the UTF-8 ones: it is read all the same.
            for line in f.read_bytes().replace(b'\0', b'').decode('utf-8', 'replace').lstrip('\ufeff\ufffd').splitlines():
                key, sep, value = line.partition(':')
                if sep:
                    kv[key.strip()] = value.split('#')[0].strip().strip('"\'')
            # Spec X40 D7: `queue: local` keeps what is noted here on this computer; nothing of it goes to the server.
            # Any other value written there is read as local too: a promise to keep things here fails closed.
            local = kv.get('queue', 'server').lower() != 'server'
            # `extract: off` turns all quiet capture off here (G7 item 6), and fails closed the same way: only a yes is one.
            extract = kv.get('extract', 'on').lower() in ('on', 'yes', 'true')
            if kv.get('project') and kv.get('folder_id'):
                return {'project': kv['project'], 'folder_id': kv['folder_id'], 'extract': extract,
                        'root': str(d), 'local': local}
            if kv.get('hub', '').lower() in ('true', 'yes', 'on'):
                return {'hub': True, 'extract': extract, 'root': str(d), 'local': local}
            return None
    return None


def setting(root):
    """What the file in this very folder says now. None when it says nothing: the folder is gone, its file is away for now (another
    git branch) or cannot be opened. One in a folder above does not speak for it."""
    try:
        now = binding(root) if root and os.path.isdir(root) else None
    except OSError:
        return None
    return now if now and now['root'] == root else None


def turned_off(root):
    """The folder this waiting thing was noted in says `extract: off` now. What an earlier version left names no folder: it goes on."""
    now = setting(root)
    return bool(now) and not now['extract']


def item_id(project, type_, title):
    """The same thing captured twice gets the same id, so it is queued once."""
    return hashlib.sha256(f'{project}\n{type_}\n{title.strip().lower()}'.encode()).hexdigest()[:12]


# What this computer keeps (the queue, the jobs, how far each conversation was read, the maps, a hub's answers) is one
# server's, and each server has its own home for it: nothing of one is sent to, read for or named to another. The first
# server's home is the plugin's data folder itself; the others are in servers/. Everywhere below, `data_dir` is a home.
# `server.json` in it has the server's address, and since when it is the one set again: days when another was set do not
# count against what waits.

def base_of(data_dir):
    """The plugin's data folder, from it or from a home in it: what is the computer's and not a server's is there."""
    d = Path(data_dir)
    return d.parent.parent if d.parent.name == 'servers' else d


@contextlib.contextmanager
def shared(data_dir):
    """The lock of the files in base_of(), which no Queue's lock covers. It may be taken inside a Queue's, never around one."""
    with open(base_of(data_dir) / 'servers.lock', 'w') as f:
        ctx_auth.lock_file(f)
        yield


def homes(data_dir):
    """{address: home} of every server this computer kept something for."""
    base = base_of(data_dir)
    return {u: d for d in (*sorted((base / 'servers').glob('*')), base) for u in [read_json(d / 'server.json', {}).get('url')] if u}


def home(data_dir, url=None):
    """The home of a server (None: the one set), made the first time it is asked for."""
    base, here = base_of(data_dir), server()
    url, last = url or here, base / 'set.json'
    known = homes(base)
    if url in known and here in known and read_json(last, None) == here:
        return known[url]
    base.mkdir(parents=True, exist_ok=True)
    with shared(base):  # several hooks start together
        known = homes(base)
        if not known:
            known[here] = base
            write(base / 'server.json', json.dumps({'url': here}))
        for u in (here, url):
            if u not in known:
                known[u] = base / 'servers' / hashlib.sha256(u.encode()).hexdigest()[:12]
                known[u].mkdir(parents=True, exist_ok=True)
                write(known[u] / 'server.json', json.dumps({'url': u}))
        if read_json(last, here) != here:
            write(known[here] / 'server.json', json.dumps({'url': here, 'since': time.time()}))
        write(last, json.dumps(here))
    return known[url]


def folder_server(data_dir, folder_id):
    """The server a bound folder is on, once that is known, else the one set."""
    return read_json(base_of(data_dir) / 'folders.json', {}).get(folder_id) or server()


def set_since(data_dir):
    """Since when this home's server is the one set again; now, while another is: what waits here does not grow old."""
    me = read_json(Path(data_dir) / 'server.json', {})
    return me.get('since', 0) if me.get('url', server()) == server() else time.time()


def talk_home(data_dir, sid):
    """The home a conversation belongs to: the one that has read of it, or has it waiting, else this one. It stays with that
    server when it is resumed with another one set, and waits: no part of it is read for two servers."""
    known = lambda d: sid in read_json(d / 'offsets.json', {}) or any((d / 'todo').glob(f'{sid}-*.json'))
    return next((d for d in homes(data_dir).values() if sid and d != Path(data_dir) and known(d)), data_dir)


def parse(summary, project, dropped):
    """What a compact summary lists under its last exact heading line (its own analysis may name the heading too), and whether it
    answered at all: the heading is asked for even with nothing to list. Without it, or with something under it that is no list,
    nobody knows what was left out."""
    lines = [l.strip() for l in summary.splitlines()]
    starts = [i for i, l in enumerate(lines) if l == HEADING]
    under = [l for l in lines[starts[-1] + 1:] if l and l != '</summary>'] if starts else []
    found = items(under, project, stop=True, dropped=dropped)
    return found, bool(starts) and all(l.startswith('- ') for l in under) and bool(found or dropped or not under)


def words(text):
    """Lower case, markdown and punctuation out. The Thai block is kept whole: \\w drops its vowel and tone marks."""
    return re.sub(r'[^\w\u0e00-\u0e7f]+|_', ' ', text.lower()).strip()


def named(project):
    """What conversations call a project, and the model is asked by: its slug, without the team of one bound by `<team>/<slug>`."""
    return project.rpartition('/')[2]


def items(lines, project, stop, dropped=None):
    """This project's item lines, at most MAX_ITEMS; with stop, the first line that is not one ends the list.

    A line ends with whose it is. Another project's or client's is dropped: it must not reach this
    project's team. One that does not say, or names no one, is kept marked unsure, for the user to decide.
    What was dropped goes into `dropped` (the names only), so a name the model spelled some other way shows
    in the log.
    """
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not line.startswith('- '):
            if stop:
                break
            continue
        parts = [p.strip() for p in line[2:].split('|')]
        if len(parts) < 2 or parts[0] not in TYPES or not parts[1]:
            continue
        said = parts.pop() if len(parts) > 3 else ''
        whose = words(said)
        # 'acme', '**Acme** project', 'acme labs' for acme-labs; for `<team>/<slug>` the slug too, but not another team's.
        theirs = '/' in project and re.search(rf'[\w-]/{re.escape(named(project))}(?![\w-])', said.lower())
        mine = any(f' {words(p)} ' in f' {whose} ' for p in ([project] if theirs else [project, named(project)]))
        if not mine and whose not in UNKNOWN:
            if dropped is not None:
                dropped.append(whose)
            continue
        body = ' | '.join(parts[2:]) or parts[1]
        out.append({'type': parts[0], 'title': parts[1], 'body': body, **({} if mine else {'unsure': True})})
        if len(out) == MAX_ITEMS:
            break
    return out


class Queue:
    """pending.jsonl, read and rewritten under one lock: several sessions can end at once.

    decided.json holds the ids the user already sent or declined, for KEEP_DAYS: a later compact
    summary of the same conversation repeats its earlier section, and those must not queue again.
    """

    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.path = self.dir / 'pending.jsonl'
        self.decided_path = self.dir / 'decided.json'

    def __enter__(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = open(self.dir / 'pending.lock', 'w')
        ctx_auth.lock_file(self.lock)
        self.items = []
        if self.path.exists():
            for line in self.path.read_text(encoding='utf-8').splitlines():
                try:
                    self.items.append(json.loads(line))
                except ValueError:
                    pass
        since = set_since(self.dir)
        old = lambda at, days: max(at, since) < time.time() - days * 86400
        # An entry for the server's queue not sent yet stays until the sync worker has sent it (spec X40 D2).
        kept = [i for i in self.items if (i.get('queue') == 'server' and not i.get('synced')) or not old(max(i.get('at', 0), i.get('synced') or 0), KEEP_DAYS)]
        self.changed = len(kept) != len(self.items)
        self.items = kept
        try:
            decided = json.loads(self.decided_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            decided = {}
        self.decided = {k: v for k, v in decided.items() if not old(v, KEEP_DAYS)}
        self.decided_changed = len(self.decided) != len(decided)
        try:
            offsets = json.loads((self.dir / 'offsets.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            offsets = {}
        # How far each session's transcript has been read: {session_id: [byte offset, when]}, kept as long as a job waits to read on.
        waiting = {f.name.rsplit('-', 1)[0] for f in (self.dir / 'todo').glob('*.json')}
        self.offsets = {k: v for k, v in offsets.items() if isinstance(v, list) and len(v) == 2 and (k in waiting or not old(v[1], OFFSET_KEEP_DAYS))}
        self.offsets_changed = len(self.offsets) != len(offsets)
        return self

    def add(self, found, project, folder_id, session_id, source, server=False, root=None):
        """Queue what was found, skipping what is queued or decided already. `server`: for the server's queue (spec X40
        D2), sent by the sync worker; an item the extractor was unsure of has no place there and is left out. `root`: the
        folder it was noted in, looked at again before it is sent."""
        have = {i['id'] for i in self.items} | set(self.decided)
        for f in found:
            if server and f.get('unsure'):
                continue
            iid = item_id(project, f['type'], f['title'])
            if iid in have:
                continue
            have.add(iid)
            self.items.append({'id': iid, 'at': int(time.time()), 'project': project, 'folder_id': folder_id, 'session_id': session_id,
                               'source': source, **f, **({'queue': 'server', 'root': root} if server else {})})
            self.changed = True

    def add_file(self, f, project, folder_id, server=False):
        """Queue a file at its current content: an earlier entry for the same path is replaced. `server`: for the
        server's queue, f carrying its `rel_path` (spec X40 D3)."""
        iid = item_id(project, 'file', f'{f["path"]}\n{f["sha256"]}')
        if iid in self.decided or any(i['id'] == iid for i in self.items):
            return False
        self.items = [i for i in self.items if not (i['type'] == 'file' and i.get('path') == f['path'])]
        self.items.append({'id': iid, 'at': int(time.time()), 'project': project, 'folder_id': folder_id, 'session_id': None,
                           'source': 'file', 'type': 'file', 'title': f['title'], 'body': size_text(f['size']), **f,
                           **({'queue': 'server'} if server else {})})
        self.changed = True
        return True

    def read_to(self, session_id, offset):
        """Never backwards: a compact may have moved it on while the extractor was running. A session
        held with capture off stays unread for good."""
        held = self.offsets.get(session_id, [0])[0]
        if held != NEVER:
            self.offsets[session_id] = [max(offset, held), int(time.time())]
            self.offsets_changed = True

    def never(self, session_id, at=NEVER):
        """This session was held with capture off: no extractor ever reads it, even after it is back on."""
        self.offsets[session_id] = [at, int(time.time())]
        self.offsets_changed = True

    def role_again(self, session_id):
        """The map kept now lets the user write: a session held at its start by the role of the last map is read after all."""
        if isinstance(self.offsets.get(session_id, [0])[0], float):
            del self.offsets[session_id]
            self.offsets_changed = True

    def finish(self, ids):
        """Take these items out of the queue and remember them as decided."""
        before = len(self.items)
        self.items = [i for i in self.items if i['id'] not in ids]
        self.changed = self.changed or len(self.items) != before
        now = int(time.time())
        for i in ids:
            self.decided[i] = now
        self.decided_changed = self.decided_changed or bool(ids)
        return before - len(self.items)

    def __exit__(self, *exc):
        if not exc[0]:
            if self.changed:
                write(self.path, ''.join(json.dumps(i, ensure_ascii=False) + '\n' for i in self.items))
            if self.decided_changed:
                write(self.decided_path, json.dumps(self.decided))
            if self.offsets_changed:
                write(self.dir / 'offsets.json', json.dumps(self.offsets))
        self.lock.close()


def size_text(n):
    return f'{n / 1024 / 1024:.1f} MB' if n >= 1024 * 1024 else f'{max(1, round(n / 1024))} KB'


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def folder_files(data_dir, root):
    """(mtime, path, size) of the files under a bound folder that are offered: the types the converter reads, up to
    the server's size, outside hidden folders, dependencies, and folders bound on their own."""
    found, seen = [], 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith('.') and x not in SKIP_DIRS and not (Path(d) / x / BIND_FILE).exists()]
        seen += len(dirs) + len(files)
        if seen > MAX_WALK:
            log(data_dir, f'scan {root}: more than {MAX_WALK} entries, stopped')
            break
        for name in files:
            if name.startswith(('.', '~$')) or not name.lower().endswith(FILE_TYPES):
                continue
            path = os.path.join(d, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if 0 < st.st_size <= MAX_FILE_BYTES:
                found.append((st.st_mtime, path, st.st_size))
    return found


def scan(data_dir, bound, queue=True):
    """Queue the files under the bound folder made or changed since its last scan; returns how many.

    The first scan of a folder only notes the time: files from before it was bound are not offered. It looks at the newest
    MAX_FILES_PER_SCAN; when more changed, the next scan goes on from there (`rest`, spans of time not come to yet).
    Without queue (capture off) it only moves the time on, so nothing from that time is offered later.
    """
    root = bound['root']
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    lock = open(Path(data_dir) / 'scan.lock', 'w')
    ctx_auth.lock_file(lock)
    try:
        marks = read_json(Path(data_dir) / 'scan.json', {})
        started = time.time()
        since = marks.get(root)
        rest = f'{root}\n{bound["folder_id"]}'  # a key of its own, and the project's: the folder may be bound to another
        spans = [*marks.get(rest, []), [since, None]] if since is not None and queue else []
        # The newest first; a time that has not come yet (an archive, another clock) after those, as it is newer every time.
        found = sorted((f for f in folder_files(data_dir, root) if any(lo < f[0] and (not hi or [*f[:2]] < hi) for lo, hi in spans)),
                       key=lambda f: (f[0] <= started, f), reverse=True)
        if queue:
            marks.pop(rest, None)
        if len(found) > MAX_FILES_PER_SCAN:
            log(data_dir, f'scan {root}: {len(found)} files changed, queued the newest {MAX_FILES_PER_SCAN}')
            last = [*found[MAX_FILES_PER_SCAN - 1][:2]]
            if last[0] <= started:
                marks[rest] = [[lo, min(hi or last, last)] for lo, hi in spans]
        sent = read_json(Path(data_dir) / 'files.json', {})
        added = 0
        with Queue(data_dir) as q:
            for _, path, size in found[:MAX_FILES_PER_SCAN]:
                title = os.path.relpath(path, root)
                try:
                    digest = sha256(path)
                except OSError as e:  # unreadable (an iCloud placeholder, no permission, gone): next scan
                    log(data_dir, f'scan {root}: {title} not read ({type(e).__name__})')
                    continue
                if sent.get(f'{bound["folder_id"]}\n{title}', {}).get('sha256') == digest:
                    continue  # saved again without a change
                # Spec X40 D3: under the bound folder's own name, so two folders of one project on this computer differ.
                rel = '/'.join((Path(root).name, *Path(title).parts))
                added += q.add_file({'path': path, 'title': title, 'size': size, 'sha256': digest, 'rel_path': rel, 'root': root},
                                    bound['project'], bound['folder_id'], server=not bound.get('local'))
        marks[root] = started
        write(Path(data_dir) / 'scan.json', json.dumps(marks))
        return added
    finally:
        lock.close()


def sweep(data_dir, fields, hook):
    """Hand the extractor the transcripts of this folder that no SessionEnd covered; `fields` say whose they are."""
    transcript, sid = hook.get('transcript_path'), hook.get('session_id')
    if not transcript:
        return 0
    now, todo, day = time.time(), Path(data_dir) / 'todo', fields['day']
    with Queue(data_dir) as q:
        offsets = dict(q.offsets)
    n = 0
    found = []
    for t in Path(transcript).parent.glob('*.jsonl'):
        try:
            found.append((t.stat(), t))
        except OSError:
            continue
    for st, t in sorted(found, key=lambda x: x[0].st_mtime, reverse=True):
        if n == MAX_SWEEP or now - st.st_mtime > SWEEP_HOURS * 3600 or st.st_mtime < day:
            break
        if t.stem == sid or not plain(t.stem) or now - st.st_mtime < IDLE_MINUTES * 60:
            continue
        held = offsets.get(t.stem, [0])[0]
        if held == NEVER or st.st_size <= held or any(todo.glob(f'{t.stem}-*.json')) or talk_home(data_dir, t.stem) != data_dir:
            continue
        if too_short(t, held, day):
            continue  # it waits for what is said next, and takes no other's turn
        add_job(data_dir, t.stem, t, {'swept': True, **fields})
        n += 1
    return n


def add_job(data_dir, sid, transcript, fields):
    """A conversation for the worker, where it ends now; `fields` say whose it is, and since which `day`: the job may wait for weeks.
    One file per ending: a session resumed and ended again while its last job runs gets a new job."""
    todo = Path(data_dir) / 'todo'
    todo.mkdir(parents=True, exist_ok=True)
    write(todo / f'{sid}-{time.time_ns()}.json', json.dumps({
        'session_id': sid, 'transcript_path': str(transcript), 'end': whole_lines(transcript) if os.path.isfile(transcript) else 0, **fields}))


class Refused(Exception):
    """The server's refusal of a call: its error code, and what it says about it."""

    def __init__(self, code, detail):
        said = '; '.join(str(x) for x in (*(detail.get('kinds') or []), *(detail.get(k) for k in ('field', 'reason', 'needs', 'max_bytes', 'hint', 'fix', 'say'))) if x)
        self.code, self.detail, self.said = code, detail, f' ({said})' if said else ''
        super().__init__(f'{code}{self.said}')


class Later(Exception):
    """Claude or the server cannot be asked now. It says nothing of the job, which waits, and the next would hear the same."""


BUSY = ('busy', 'rate_limited', 'switched_off', 'internal', 'limit_reached')  # of the server or the team, not of the file: these pass
FINAL = ('invalid', 'secret', 'forbidden', 'not_found', 'exists', 'unchanged')  # about this file or this person: the same however often it is asked


def passes(e):
    """Whether an upload's failure is one to wait out: no network, no login, the server busy or not answering."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (401, 408, 425, 429) or e.code >= 500
    if isinstance(e, Refused):
        return e.code in BUSY
    return isinstance(e, (Later, urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout, http.client.HTTPException))


def call(name, args):
    """One MCP tool call on the server; the result's data, or Refused."""
    token = ctx_auth.access_token()
    if not token:
        raise Later('not logged in (/crystix:login)')
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}).encode()
    req = urllib.request.Request(server() + '/mcp', body, {
        'Authorization': f'Bearer {token}', 'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream', 'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=CALL_SECONDS) as r:
        raw = r.read().decode()
    if not raw.lstrip().startswith('{'):  # an event stream: the last data line is the answer
        raw = [l[5:] for l in raw.splitlines() if l.startswith('data:')][-1]
    result = json.loads(raw)['result']
    out = json.loads(''.join(c.get('text', '') for c in result.get('content', [])))
    if out.get('resultType') == 'error':
        raise Refused(out.get('error'), out)
    return out.get('data', out)


def server():
    return (os.environ.get('CLAUDE_PLUGIN_OPTION_URL') or SERVER).rstrip('/')


def rest(data_dir, method, path, body=None):
    """One call to the server's queue routes (spec X40 D1): (status, answer). Status 0 is no answer (offline, not logged
    in). A 401 refreshes the token once, as a token that expired in between is not a reason to wait a session."""
    token = ctx_auth.access_token()
    for again in (True, False):
        if not token:
            return 0, {'error': 'not logged in'}
        req = urllib.request.Request(server() + path, None if body is None else json.dumps(body).encode(), {
            'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'User-Agent': USER_AGENT,
            'X-Ctx-Device': ctx_auth.device_id(base_of(data_dir)), 'X-Ctxsync-Plugin': ctx_auth.version()}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=CALL_SECONDS) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            if e.code == 401 and again:
                token = ctx_auth.access_token(refused=token)
                continue
            try:
                return e.code, json.loads(e.read() or b'{}')
            except ValueError:
                return e.code, {}
        except (OSError, ValueError) as e:
            return 0, {'error': type(e).__name__}
    return 0, {}


SYNC_BATCH = 20  # the server's SUBMIT_BATCH_MAX, per list


def settle(data_dir, done=(), errors=None, index=None, gave_up=(), folders=()):
    """One call's outcome, written at once under the queue's lock (index.json and lost.json with it): a worker that
    stops after this never sends those entries again (review round 1)."""
    now = int(time.time())
    with Queue(data_dir) as q:
        for i in q.items:
            if i['id'] in done:
                i['synced'] = now
                i.pop('sync_error', None)
            elif i['id'] in (errors or {}):
                i['sync_error'] = errors[i['id']]
        q.changed = True
        if index:
            path = Path(data_dir) / 'index.json'
            write(path, json.dumps({**read_json(path, {}), **index}, ensure_ascii=False))
        learn(data_dir, folders)
        if gave_up:
            # Said once at the next session start: nothing given up on goes unsaid (decision a).
            log(data_dir, f'queue: {len(gave_up)} not kept ({"; ".join(sorted({w for _, w in gave_up}))})')
            path = Path(data_dir) / 'lost.json'
            write(path, json.dumps(read_json(path, []) + [{'project': i['project'], 'title': i['title'], 'why': w} for i, w in gave_up], ensure_ascii=False))


def learn(data_dir, folders):
    """These folders are on the server set now: what is noted in one of them waits for it when another is set."""
    path = base_of(data_dir) / 'folders.json'
    new = {f: server() for f in folders if f}
    if new.items() <= read_json(path, {}).items():
        return
    with shared(data_dir):
        write(path, json.dumps({**read_json(path, {}), **new}))


def send_queue(data_dir):
    """Spec X40 D2 D3: what was noted for the server's queue goes up, per project and session, at most 20 a call.
    Sent entries stay, marked synced, for KEEP_DAYS: their ids keep a later summary of the same talk out. One not sent
    stays until it is, however long this computer is offline or set to another server."""
    with Queue(data_dir) as q:
        waits = [dict(i) for i in q.items if i.get('queue') == 'server' and not i.get('synced')]
        # The folder was turned off (`extract: off`) while they waited: nothing of it leaves this computer on its own.
        # Not marked decided: it can be noted again, from a folder that is on.
        off = {i['id'] for i in waits if turned_off(i.get('root'))}
        q.items, q.changed = [i for i in q.items if i['id'] not in off], q.changed or bool(off)
        todo = [i for i in waits if i['id'] not in off]
    groups = {}
    for i in todo:
        groups.setdefault((i['project'], i.get('session_id') or '', i['type'] == 'file'), []).append(i)
    for (project, sid, files), entries in groups.items():
        for k in range(0, len(entries), SYNC_BATCH):
            chunk = entries[k:k + SYNC_BATCH]
            body = {'project': project, **({'session_id': sid} if sid else {})}
            if files:
                body['files'] = [{'folder_id': i['folder_id'], 'name': os.path.basename(i['path']), 'size': i['size'],
                                  'sha256': i['sha256'], 'rel_path': i['rel_path']} for i in chunk]
            else:
                body['items'] = [{**({'folder_id': i['folder_id']} if i.get('folder_id') else {}),
                                  'frontmatter': {'type': i['type'], 'title': i['title']}, 'body': i['body']} for i in chunk]
            status, out = rest(data_dir, 'POST', '/queue', body)
            ids = {i['id'] for i in chunk}
            if status == 200:
                index, gave_up, answered, folders = {}, [], set(), set()
                for r in out.get('files' if files else 'results') or []:
                    i = chunk[r['index']]
                    answered.add(i['id'])
                    if r.get('ok'):
                        folders.add(i.get('folder_id'))
                    if r.get('ok') and files:
                        index[r['id']] = {'path': i['path'], 'title': i['title'], 'sha256': i['sha256'], 'project': i['project']}
                    elif not r.get('ok') and r.get('error') != 'replaced':
                        gave_up.append((i, f'refused by the server ({r.get("error")})'))
                settle(data_dir, answered, index=index, gave_up=gave_up, folders=folders)  # one not answered for is sent again
            elif status == 400 and out.get('error') == 'queue_full':
                # The map tells the user the queue is full (S6): these are not kept for later.
                settle(data_dir, ids, gave_up=[(i, 'the team queue was full') for i in chunk])
            elif status in (400, 403, 404) and out.get('error'):
                # The server's own refusal (not a member, not allowed to write, not a shape it takes): waiting will
                # not change it. A 4xx without its JSON error is a proxy or an older server: kept, as offline is.
                settle(data_dir, ids, gave_up=[(i, f'refused by the server ({out["error"]})') for i in chunk])
            else:
                why = ('not logged in' if status == 401 or out.get('error') == 'not logged in'
                       else 'the server could not be reached' if status == 0 else out.get('message') or f'server error {status}')
                settle(data_dir, errors={i: why for i in ids})


def take_uploads(data_dir):
    """Spec X40 D4: the files the user approved (on the web or in a chat) that this computer holds become upload jobs.
    The server knows only rel_path; the full path is in index.json, kept when the file was queued, with the project by the
    name its folder is bound by."""
    if not ctx_auth.device_file(base_of(data_dir)).exists():
        return  # this installation never sent the server's queue anything, so no file there is waiting for it
    status, out = rest(data_dir, 'GET', '/queue/uploads')
    if status != 200:
        return
    index, jobs = read_json(Path(data_dir) / 'index.json', {}), Path(data_dir) / 'uploads'
    for u in out.get('uploads') or []:
        job = jobs / f'q-{u["id"]}.json'
        if job.exists():
            continue
        known = index.get(u['id'])
        if known and 'report' in known:
            report(data_dir, {'queue_id': u['id']}, known['report'])  # uploaded already; only its outcome was not heard
            continue
        if not known or not os.path.isfile(known['path']):
            report(data_dir, {'queue_id': u['id']}, {'ok': False, 'reason': 'missing'})
            continue
        jobs.mkdir(parents=True, exist_ok=True)
        write(job, json.dumps({'path': known['path'], 'title': known['title'], 'folder_id': u['folder_id'],
                               'project': known.get('project') or u['project'], 'queue_id': u['id'], 'sha256': known['sha256']}))


def sync(data_dir):
    """The queue worker: send what waits, take the approved files, upload them. One at a time."""
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    lock = open(Path(data_dir) / 'sync.lock', 'w')
    if not ctx_auth.lock_file(lock, wait=False):
        return
    try:
        send_queue(data_dir)
        take_uploads(data_dir)
    finally:
        lock.close()
    extract(data_dir, 'uploads', run_upload)


def report(data_dir, job, body):
    """The outcome of an approved file, for the server's queue (spec X40 S4); a job of the old kind has none. Heard
    (a 2xx, or the server's own JSON refusal), the file's line in index.json has done its work. Not heard, the
    outcome is kept on that line and the next sync sends only it: the file is never uploaded twice."""
    if not job.get('queue_id'):
        return
    qid = job['queue_id']
    status, out = rest(data_dir, 'POST', f'/queue/uploads/{qid}', body)
    if body['ok'] and out.get('error') == 'invalid' and out.get('field') == 'attachment_id':
        # attach_file said unchanged with a teammate's version: the server takes only a version this user uploaded.
        status, out = rest(data_dir, 'POST', f'/queue/uploads/{qid}', {'ok': False, 'reason': 'refused:unchanged'})
    heard = 200 <= status < 300 or (400 <= status < 500 and status != 401 and out.get('error'))
    with Queue(data_dir):  # the lock settle() writes index.json under
        path = Path(data_dir) / 'index.json'
        index = read_json(path, {})
        if heard:
            index.pop(qid, None)
        else:
            index[qid] = {**index.get(qid, {}), 'report': body}
        write(path, json.dumps(index, ensure_ascii=False))


def run_upload(data_dir, path):
    job = json.loads(path.read_text(encoding='utf-8'))
    try:
        upload(data_dir, path, job)
    except Refused as e:
        if e.code not in FINAL:
            raise
        # The server's own answer about this file: asking again would not change it, and the person needs to know what it was.
        result(data_dir, job, False, f'refused by the server: {"it holds a secret" if e.code == "secret" else e.code}{e.said}')
        report(data_dir, job, {'ok': False, 'reason': 'secret' if e.code == 'secret' else f'refused:{e.code}'})
        path.unlink()


def units(text):
    """Its length as the server counts it."""
    return len(text.encode('utf-16-le', 'surrogatepass')) // 2


def sent_name(title):
    """The name a file goes by on the server, which takes no slash and FILE_NAME_MAX characters: the folders it is in, then its
    own name. One that is too long loses folders from the front, for a mark of the whole path: two files never become one."""
    parts = title.replace(os.sep, '/').split('/')
    if units(' - '.join(parts)) <= FILE_NAME_MAX:
        return ' - '.join(parts)
    mark = hashlib.sha256(title.encode('utf-8', 'surrogatepass')).hexdigest()[:8]
    while len(parts) > 1 and units(' - '.join([mark, *parts])) > FILE_NAME_MAX:
        parts.pop(0)
    stem, kind = os.path.splitext(' - '.join([mark, *parts]))
    while units(stem + kind) > FILE_NAME_MAX:
        stem = stem[:-1]
    return stem + kind


def upload(data_dir, path, job):
    file, folder_id, title = job['path'], job['folder_id'], job['title']
    if not os.path.isfile(file):
        result(data_dir, job, False, 'the file is no longer there')
        report(data_dir, job, {'ok': False, 'reason': 'missing'})
        path.unlink()
        return
    md, note = convert.to_markdown(file)
    with open(file, 'rb') as f:
        data = f.read()
    key = f'{folder_id}\n{title}'
    known = read_json(Path(data_dir) / 'files.json', {}).get(key)
    target = {'attachment_id': known['attachment_id'], 'base_version': known['version']} if known else {}
    up = call('request_upload', {'folder_id': folder_id, 'size': len(data)})
    put = urllib.request.Request(up['upload_url'], data, {'User-Agent': USER_AGENT}, method='PUT')
    with urllib.request.urlopen(put, timeout=CALL_SECONDS):
        pass
    args = {'upload_ref': up['upload_ref'], 'folder_id': folder_id, 'name': sent_name(title),
            'mime': MIMES.get(os.path.splitext(file)[1].lower(), 'application/octet-stream')}
    if md is not None:
        args['converted_md'] = md
    # Enough for the longest way through: not_found, then exists, then conflict, then done.
    for _ in range(4):
        try:
            done = call('attach_file', {**args, **target})
            break
        except Refused as e:
            if e.code == 'unchanged':
                done = {'id': target['attachment_id'], 'version': e.detail['version']}
                break
            if e.code == 'exists' and e.detail.get('existing_id'):
                # The same name is on the server already (sent another way): this is its next version.
                target = {'attachment_id': e.detail['existing_id'], 'base_version': 0}
            elif e.code == 'conflict' and target:
                target['base_version'] = e.detail['current']['version']
            elif e.code == 'not_found' and target:
                target = {}  # the attachment was removed or moved: a new one
            else:
                raise
    else:
        raise RuntimeError('attach kept being refused')
    files = read_json(Path(data_dir) / 'files.json', {})
    digest = hashlib.sha256(data).hexdigest()
    files[key] = {'attachment_id': done['id'], 'version': done['version'], 'sha256': digest}
    write(Path(data_dir) / 'files.json', json.dumps(files, ensure_ascii=False))
    if job.get('sha256') and job['sha256'] != digest:
        # Approved as it was; changed since. The latest is what went up (spec X40 set 1 leftover "changed").
        note = '; '.join(x for x in (note, 'it changed after it was approved, the latest version was sent') if x)
    report(data_dir, job, {'ok': True, 'attachment_id': done['id'], 'version': done['version']})
    result(data_dir, job, True, note)
    path.unlink()


MIMES = {
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pdf': 'application/pdf', '.md': 'text/markdown', '.csv': 'text/csv', '.txt': 'text/plain',
}


def result(data_dir, job, ok, note):
    with results_lock(data_dir), open(Path(data_dir) / 'results.jsonl', 'a', encoding='utf-8') as f:
        f.write(json.dumps({'project': job['project'], 'title': job['title'], 'ok': ok, 'note': note}, ensure_ascii=False) + '\n')


class results_lock:
    """results.jsonl is appended by upload workers while a session start reads and empties it."""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'results.lock'

    def __enter__(self):
        self.f = open(self.path, 'w')
        ctx_auth.lock_file(self.f)

    def __exit__(self, *exc):
        self.f.close()


def write(path, text):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(text, encoding='utf-8')
    ctx_auth.replace(tmp, path)


def plain(session):
    return bool(re.fullmatch(r'[A-Za-z0-9-]+', session or ''))


def shown_path(data_dir, session):
    """Where a list shown to this session is remembered; None for a session id that is not plain."""
    return Path(data_dir) / 'shown' / f'{session}.json' if plain(session) else None


def entries(path, start=0, end=None):
    """Each whole line of a conversation after byte `start`: where it ends, and the user's or the AI's entry in it, else None.

    Only whole lines count, so a line still being written is read next time. The format is Claude
    Code's own and may change: lines that do not parse, and entry types not known here, are None.
    """
    with open(path, 'rb') as f:
        f.seek(start)
        for raw in f:
            start += len(raw)
            if not raw.endswith(b'\n') or end is not None and start > end:
                return
            try:
                e = json.loads(raw)
            except ValueError:
                e = None
            yield start, e if isinstance(e, dict) and e.get('type') in ('user', 'assistant') else None


def spoken(e):
    """The words of an entry; '' for a tool's, a command's, a compaction's or Claude Code's own."""
    if e.get('isMeta') or e.get('isCompactSummary'):
        return ''
    m = e.get('message')
    c = m.get('content') if isinstance(m, dict) else None
    parts = [c] if isinstance(c, str) else [b.get('text', '') for b in c if isinstance(b, dict) and b.get('type') == 'text'] if isinstance(c, list) else []
    text = '\n'.join(p for p in parts if isinstance(p, str) and p.strip()).strip()
    return '' if text.startswith(('<command-', '<local-command')) else text


def said_at(e):
    """The time of an entry; None when it does not say."""
    try:
        return datetime.fromisoformat(e['timestamp'].replace('Z', '+00:00')).timestamp()
    except (KeyError, AttributeError, ValueError):
        return None


def said(e):
    """An entry as the models are given it; '' for one with no words."""
    text = spoken(e)
    return ('USER: ' if e['type'] == 'user' else 'AI: ') + text if text else ''


def conversation(path, start, end=None, user_only=False):
    """The user's and the AI's words after byte `start`, the offset read up to, and how many user or AI
    entries there were (a compaction writes large entries with no words in them; zero entries in a
    long stretch is what a changed format looks like)."""
    out, seen = [], 0
    for start, e in entries(path, start, end):
        if e:
            seen += 1
            text = '' if user_only and e['type'] != 'user' else said(e)
            if text:
                out.append(text)
    return '\n\n'.join(out), start, seen


def enough(path, start):
    """Would conversation() give MIN_CHARS or more from byte `start` on? It reads no further than it must."""
    n = -2
    for _, e in entries(path, start):
        n += len(text) + 2 if e and (text := said(e)) else 0  # and the empty line between two
        if n >= MIN_CHARS:
            return True
    return False


def bound_to(place):
    """What a folder is bound to, as `folders.json` has it: the id of the project's folder, as two projects can have one name."""
    return place.get('folder_id', 'hub')


def seen(data_dir, place, cwd):
    """When the day began that this folder was first seen bound to what it is bound to now. That day is kept, one date a folder:
    its file's own time moves with a git checkout and comes along with a copy. Bound to something else, it counts anew; found not
    bound, it is forgotten."""
    path, here, today = base_of(data_dir) / 'folders.json', Path(cwd).resolve(), str(date.today())

    def now(days):
        days = {r: v for r, v in days.items() if Path(r) not in (here, *here.parents) or setting(r)}
        if place:
            to, was = bound_to(place), days.get(place['root'], [None])
            days[place['root']] = [to, min(was[1], today) if was[0] == to else today]  # a clock can have been ahead
        return days
    was = read_json(path, {}).get('days', {})
    days = now(was)
    if days != was:
        with shared(data_dir):
            kept = read_json(path, {})
            days = now(kept.get('days', {}))
            write(path, json.dumps({**kept, 'days': days}))
    return datetime.fromisoformat(days[place['root']][1]).timestamp() if place else None


def unread_from(path, held, day):
    """Where to read a conversation on from, `held` being how far it was read. What was said before the day its folder was bound,
    to this project, is left out."""
    at = max(0, held)
    for end, e in entries(path, at):
        if e and (said_at(e) or day) >= day:
            break
        at = end if e else at
    return at


def too_short(path, held, day):
    """Is what is unread in a conversation too little to be read? One that cannot be opened now is left for later too."""
    try:
        return not enough(path, unread_from(path, held, day))
    except OSError:
        return True


def last_work(path):
    """(where it ends, when) of the last thing somebody said or did in a conversation, None when nothing says when."""
    size = os.path.getsize(path)
    for back in (1_000_000, size):  # the end of the file is enough, unless one line is longer
        last = None
        for end, e in entries(path, max(0, size - back)):
            # A command of Claude Code's own (/model) is nobody at work; what a tool answered is.
            work = e and (e['type'] == 'assistant' or spoken(e) or 'toolUseResult' in e)
            last = (end, said_at(e)) if work and said_at(e) else last
        if last:
            return last
    return None


def paused(path):
    """At a message: where in the conversation a silence of more than IDLE_MINUTES began, None when there was none. The message
    itself is not in the file yet (measured, CLI 2.1.354 and 2.1.357)."""
    end, at = last_work(path) or (None, time.time())
    return end if time.time() - at > IDLE_MINUTES * 60 else None


def whole_lines(path):
    """The file's size up to its last complete line: the line after it may still be being written."""
    with open(path, 'rb') as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - 1_000_000))
        tail = f.read()
    return size - len(tail) + tail.rfind(b'\n') + 1


# Spec X40 E5: the extractor outlives the hook. POSIX: its own session. Windows: detached, its own process group,
# and no console window for `claude -p`. It runs where no project's settings apply: / on POSIX, the home folder on
# Windows (a drive root may not be readable).
WINDOWS = os.name == 'nt'
DETACH = ({'creationflags': subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS
          else {'start_new_session': True})
# Claude Code's runtime may hold its children in a job that is killed when it exits; leave it where it allows that
# (T6b confirms). Where it does not, CreateProcess refuses the flag and the plain DETACH is used.
BREAKAWAY = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0)
NO_WINDOW = {'creationflags': subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
QUIET_DIR = os.path.expanduser('~') if WINDOWS else '/'


def detach(*args):
    """Run a command of this script detached from the hook, which has 1.5 seconds at session end."""
    run = lambda flags: subprocess.Popen([sys.executable, os.path.abspath(__file__), *args], cwd=QUIET_DIR, **flags,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if WINDOWS:
        try:
            return run({'creationflags': DETACH['creationflags'] | BREAKAWAY})
        except OSError:
            pass
    run(DETACH)


def start_extractor(data_dir):
    detach('extract', data_dir)


def log(data_dir, message):
    with open(Path(data_dir) / 'extract.log', 'a', encoding='utf-8') as f:
        f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + message + '\n')


def extract(data_dir, folder='todo', run=None):
    """Work through todo/ (or uploads/), each job once per run; another worker on the same folder already
    running means this one stops.

    After the lock is let go, todo/ is looked at once more: a job written while this run was finishing
    started an extractor that found the lock taken and stopped.

    Once Claude or the server cannot be asked, no other job of this run asks: each waits for the same reason. Of the
    conversations that waited (for Claude, or for this server to be set again), or that sweep() found, a run reads MAX_SWEEP at most: quota that just came back is not
    spent on them at once. The one asked longest ago goes first, so one that always fails does not hold up the others.
    """
    tried, again, cannot = set(), 0, None
    todo = Path(data_dir) / folder
    while True:
        lock = open(Path(data_dir) / f'{folder}.lock' if folder != 'todo' else Path(data_dir) / 'extract.lock', 'w')
        if not ctx_auth.lock_file(lock, wait=False):
            return
        while True:
            jobs = [(p, read_json(p, None)) for p in todo.glob('*.json') if p.name not in tried]
            if not jobs:
                break
            path, job = min(jobs, key=lambda j: (j[1].get('asked', 0) if isinstance(j[1], dict) else 0, j[0].name))
            # Of one conversation's parts the first said goes first: a later one would be read together with it, and cut to MAX_CHARS.
            if folder == 'todo':
                path, job = min((j for j in jobs if j[0].name.rsplit('-', 1)[0] == path.name.rsplit('-', 1)[0]), key=lambda j: j[0].name)
            tried.add(path.name)
            if isinstance(job, dict):
                if cannot:
                    failed(data_dir, path, cannot, waits=True)
                    continue
                if folder == 'todo' and (job.get('why') or job.get('attempts') or job.get('swept') or path.stat().st_mtime < set_since(data_dir)):
                    if again == MAX_SWEEP:
                        continue
                    again += 1
            try:
                (run or run_job)(data_dir, path)
            except Exception as e:  # one bad job must not stop the others, or escape MAX_ATTEMPTS
                cannot = str(e) if isinstance(e, Later) else None
                failed(data_dir, path, cannot or f'{type(e).__name__}: {e}', waits=passes(e), asked=True)
        lock.close()
        if not any(p.name not in tried for p in todo.glob('*.json')):
            return


def failed(data_dir, path, reason, waits=False, asked=False):
    """Keep a job that failed for its next try, or give it up and have the next session start say so: after MAX_ATTEMPTS,
    or OFFSET_KEEP_DAYS of waiting (`waits`) for a reason that is not the job's. A job file that cannot be read is dropped."""
    try:
        job = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        log(data_dir, f'{path.name}: unreadable job dropped ({reason})')
        path.unlink(missing_ok=True)
        return
    now = int(time.time())
    job.update(why=reason[:400], since=job.get('since', now), attempts=job.get('attempts', 0) + (not waits))
    if asked:
        job['asked'] = now
    if 'transcript_path' in job:
        job['name'] = talk_name(job)  # while it can be read: Claude Code removes it after a month
    tries = 'waits' if waits else f'attempt {job["attempts"]} failed'
    log(data_dir, f'{job.get("session_id") or job.get("title")}: {tries} ({reason})')
    if now - max(job['since'], set_since(data_dir)) < OFFSET_KEEP_DAYS * 86400 if waits else job['attempts'] < MAX_ATTEMPTS:
        write(path, json.dumps(job))
        return
    path.unlink(missing_ok=True)
    if 'title' in job:
        result(data_dir, job, False, job['why'])
        report(data_dir, job, {'ok': False, 'reason': 'refused:upload_failed'})
        return
    lost(data_dir, job, job['why'])
    if job.get('kind') != 'compact' and os.path.isfile(job.get('transcript_path', '')):
        # Given up on: marked as read, or every session start would hand it back again. A compact job's part was
        # marked read by postcompact; what came after is still the session end's to read.
        with Queue(data_dir) as q:
            q.read_to(job['session_id'], job.get('end') or whole_lines(job['transcript_path']))  # what was said since is another job's


def lost(data_dir, job, why):
    """What a conversation's job would have noted is not kept: said once at the next session start."""
    log(data_dir, f'{job.get("session_id")}: given up ({why})')
    all_of = job.get('projects') or [job.get('project') or '']
    one = {'project': all_of[0], 'why': why, **({'projects': all_of} if len(all_of) > 1 else {})}
    new = [{**one, 'title': i['title']} for i in job['items']] if job.get('kind') == 'compact' else [{**one, 'title': talk_name(job), 'talk': True}]
    with Queue(data_dir):
        path = Path(data_dir) / 'lost.json'
        write(path, json.dumps(read_json(path, []) + new, ensure_ascii=False))


def talk_name(job):
    """A conversation as the user knows it: how it began, and when it was last written to."""
    try:
        path = job['transcript_path']
        said = conversation(path, 0, user_only=True)[0][len('USER: '):]
        return f'{" ".join(said.split())[:NAME_CHARS]} ({time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path)))})'
    except Exception:  # gone, or a line in it that cannot be read: naming it must not fail what names it
        return job.get('name') or UNNAMED


def ask(prompt, text, seconds=EXTRACT_SECONDS):
    """One `claude -p` call with no tools, settings or MCP. (stdout, None), or (None, why it failed); Later when it cannot be asked."""
    # Windows (spec X40 E5): the running claude.exe first, as a claude.cmd on PATH goes through cmd.exe and mangles
    # the empty and multi-line arguments.
    claude = ((os.environ.get('CLAUDE_CODE_EXECPATH') or shutil.which('claude')) if WINDOWS
              else (shutil.which('claude') or os.environ.get('CLAUDE_CODE_EXECPATH')))
    try:
        r = subprocess.run([claude, '-p', '--model', EXTRACT_MODEL, '--setting-sources', '', '--strict-mcp-config',
                            '--tools', '', '--no-session-persistence', '--system-prompt', prompt],
                           input=text, capture_output=True, text=True, encoding='utf-8', timeout=seconds, cwd=QUIET_DIR,
                           **NO_WINDOW)
    except (OSError, TypeError) as e:
        raise Later(f'Claude Code could not be started: {type(e).__name__}')
    except subprocess.TimeoutExpired:
        raise Later(f'Claude Code: no answer in {seconds} seconds')
    # No quota left, not logged in, no network: it says which on stdout (measured 23 Dec 2026, CLI 2.1.357).
    if r.returncode:
        raise Later(f'Claude Code: {(r.stdout.strip() or r.stderr.strip())[:200]}')
    return r.stdout, None


def map_file(data_dir, project):
    """Where a project's map is kept. A project of one of two teams is named `<team>/<slug>`: one file all the same, and
    session-start-map.sh writes it by the same rule."""
    return Path(data_dir) / f'map-{project.replace("/", "+")}.txt'


def elsewhere_file(data_dir, project, folder_id):
    """There while the server says this folder is bound to another project of that name (G16). session-start-map.sh writes it by the
    same rule, beside the map: the project's other folders go on. A hand-written id can be longer than a file name may be."""
    return map_file(data_dir, f'{project}@{urllib.parse.quote(folder_id, safe="")[:100]}')


def held_off(data_dir, project, folder_id=None):
    """Spec X40 D5: the map says `capture: off` (a viewer or guest): nothing is noted or scanned for this project. Nor for a folder
    that is not its own."""
    try:
        if folder_id and elsewhere_file(data_dir, project, folder_id).exists():
            return True
        return 'capture: off' in map_file(data_dir, project).read_text(encoding='utf-8').splitlines()
    except OSError:
        return False


def about(data_dir, project):
    """What the gate is told the project is: the map's `about:` line (describe_project), else its name
    from the map's first line, else the slug. Read from the map the SessionStart hook cached."""
    try:
        lines = map_file(data_dir, project).read_text(encoding='utf-8').splitlines()
    except OSError:
        return named(project)
    for line in lines:
        if line.startswith('about: ') and line[7:].strip():
            return line[7:].strip()
    m = re.match(r'# แผนที่ Crystix: (.+) \(([^()]+)\)$', lines[0]) if lines else None
    return m.group(1).strip() if m and m.group(2) == named(project) else named(project)


# Spec X38 A: the person's never-note rules, as the server puts them in the head of their map. The extractor obeys
# them in every project. Their style line is how their AI talks to them; what is noted is for the team, so it stays
# in the conversation's language.
CARD_PREFIX = 'ห้ามเก็บ ('
CARD_PROMPT = " The user set these never-note rules for their own AI: list nothing they cover. {lines}."


def card(data_dir, project):
    """The never-note line of the project's cached map (in its head, before the rules), as a sentence for the
    extractor's prompt, or ''."""
    try:
        lines = map_file(data_dir, project).read_text(encoding='utf-8').splitlines()
    except OSError:
        return ''
    head = lines[:lines.index('กฎ:')] if 'กฎ:' in lines else lines
    mine = [l.strip() for l in head if l.startswith(CARD_PREFIX)]
    return CARD_PROMPT.format(lines=' / '.join(mine)) if mine else ''


VIEW_ROLES = ('ผู้อ่าน', 'แขก')  # the pick list's role words (src/core/config.ts roles) of those who cannot add


def projects(data_dir):
    """[(slug, name, can add)] from the map cached for a folder bound to nothing (spec X40 A1b C1): the pick list's
    ` · <role>`, or a one-project map's `capture: off` (a viewer's or guest's)."""
    option = os.environ.get('CLAUDE_PLUGIN_OPTION_PROJECT', '').strip()
    try:
        lines = (Path(data_dir) / f'map-{option or "default"}.txt').read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    m = re.match(r'# แผนที่ Crystix: (.+) \(([a-z0-9_-]+)\)$', lines[0]) if lines else None
    if m:
        return [(m.group(2), m.group(1).strip(), 'capture: off' not in lines)]
    return [(x.group(1), x.group(2).strip(), x.group(3) not in VIEW_ROLES)
            for x in (re.match(r'- ([a-z0-9_-]+): (.*?)(?: · ([^·]+))?$', l) for l in lines[1:]) if x]


def members(data_dir):
    """The user's projects as [(slug, name)] (see projects): a project joined since that map was fetched shows
    from the next session on."""
    return [(p, n) for p, n, _ in projects(data_dir)]


class hub_state:
    """hub.json, {hub root: {slug: 'on' | 'off' | 'asked'}}, read and written under one lock."""

    def __init__(self, data_dir, root):
        self.path, self.root = Path(data_dir) / 'hub.json', root

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = open(self.path.with_suffix('.lock'), 'w')
        ctx_auth.lock_file(self.lock)
        self.all = read_json(self.path, {})
        self.projects = dict(self.all.get(self.root) or {})
        return self

    def __exit__(self, *exc):
        if not exc[0] and self.projects != (self.all.get(self.root) or {}):
            write(self.path, json.dumps({**self.all, self.root: self.projects}, ensure_ascii=False))
        self.lock.close()



def hub_on(data_dir, root):
    with hub_state(data_dir, root) as h:
        return [p for p, v in h.projects.items() if v == 'on'][:HUB_MAX_PROJECTS]


def cache_map(path, body):
    """Keep a map for later: without the lines acted on once (the news, the catch-up, the setup line; spec X38 A B,
    X40 C3), as session-start-map.sh keeps its cache, which it shows again when a fetch fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    once = ('มีอะไรใหม่ (', 'ตั้งแต่ครั้งก่อน:', 'ตั้งค่า:')
    write(path, ''.join(l for l in body.splitlines(keepends=True) if not l.startswith(once)))


def get_map(project, seconds=CALL_SECONDS):
    """(status, map text) from the server; status 0 is no answer or not logged in. None is the map of a folder bound
    to nothing: the user's only project, or the list to pick from (a project may be named `default`).
    A refusal comes with what the server said."""
    try:
        token = ctx_auth.access_token()
    except Exception:  # a keychain or lock that fails: as for a network failure
        return 0, ''
    if not token:
        return 0, ''
    # quiet=1: kept, never shown, so it must not use up the map's once-only release notices (spec X38 B).
    query = 'quiet=1' if project is None else f'project={urllib.parse.quote(project)}&quiet=1'
    req = urllib.request.Request(f'{server()}/map?{query}', headers={'Authorization': f'Bearer {token}', 'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=seconds) as r:
            body = r.read().decode()
    except urllib.error.HTTPError as e:
        with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
            return e.code, e.read().decode()
        return e.code, ''
    except (OSError, ValueError):
        return 0, ''
    # A captive portal or proxy can answer 200 with its own page: only a body that starts like a map is one.
    return (200, body) if body.startswith('# แผนที่ Crystix') else (0, '')


def fetch_map(data_dir, project):
    """Fetch a project's map for the gate's `about:` line when the cached one is missing or old, or says the user may not
    write there: they may since. A failure keeps what is there: the gate then has the project's name, or its slug."""
    f = map_file(data_dir, project)
    if f.exists() and time.time() - f.stat().st_mtime < MAP_FRESH_HOURS * 3600 and not held_off(data_dir, project):
        return
    status, body = get_map(project)
    if status == 200:
        cache_map(f, body)


def gate(data_dir, project, transcript, start, end, day):
    """The session gate (spec X30): ('ON' | 'MIXED' | 'OFF', reason), or (None, why it failed)."""
    text = conversation(transcript, start, end, user_only=True)[0]
    if not text and start > 0:
        # Nothing typed since the last read (a second compaction while the AI worked on its own): the
        # session so far says whose work it is.
        text = conversation(transcript, unread_from(transcript, 0, day), end, user_only=True)[0]
    if not text:
        return 'OFF', 'no message from the user'
    if len(text) > GATE_CHARS:
        text = text[:GATE_CHARS // 2] + '\n\n[...]\n\n' + text[-(GATE_CHARS // 2):]
    out, why = ask(GATE_PROMPT.format(p=named(project), profile=about(data_dir, project)), text)
    if out is None:
        return None, why
    lines = out.strip().splitlines() or ['']
    # Only the word the line starts with: "None of this is…" or "OFF, not MIXED" must not read as ON or MIXED.
    m = re.match(r'\W*(ON|MIXED|OFF)\b', lines[0].strip().upper())
    return (m.group(1), ' '.join(lines[1:2]).strip()[:200]) if m else (None, f'gate answered {lines[0][:80]!r}')


def skipped(data_dir, sid, project, reason):
    """Remember a session the gate kept out, for the queue list; keeps the last SKIPPED_KEEP."""
    f = Path(data_dir) / 'skipped.jsonl'
    mine = {'session_id': sid, 'project': project}
    old = [l for l in (f.read_text(encoding='utf-8').splitlines() if f.exists() else []) if not mine.items() <= json.loads(l).items()]
    line = json.dumps({**mine, 'at': int(time.time()), 'reason': reason}, ensure_ascii=False)
    write(f, '\n'.join([*old[-(SKIPPED_KEEP - 1):], line]) + '\n')


def was_skipped(data_dir, sid):
    """Did the gate keep a part of this conversation out?"""
    f = Path(data_dir) / 'skipped.jsonl'
    old = [json.loads(l) for l in f.read_text(encoding='utf-8').splitlines()] if f.exists() else []
    return any(x['session_id'] == sid for x in old)


def as_set_now(data_dir, job):
    """The job with what the person has set for its folder since, as it may have waited for weeks: None when it is not to be read any more."""
    now = setting(job.get('root'))  # an earlier version's job has none
    if not now:
        return job
    if not now['extract']:
        return None
    if 'projects' in job:
        on = hub_on(data_dir, now['root'])
        job = {**job, 'projects': [p for p in job['projects'] if p in on]}
        if not job['projects']:
            return None
    return {**job, 'server': bool(job.get('server')) and not now['local']}  # noted under `queue: local`, it stays here


def run_compact(data_dir, path, job):
    """Items a compact summary named (postcompact) reach the queue only if the gate lets the part of the
    conversation the summary covered through."""
    transcript = Path(job['transcript_path'])
    if held_off(data_dir, job['project']):  # spec X40 D5: the role changed since the job was written
        path.unlink()
        return
    if not transcript.is_file():
        lost(data_dir, job, 'the conversation is no longer on this computer')
        path.unlink()
        return
    verdict, reason = gate(data_dir, job['project'], transcript, job['start'], job['end'], job.get('day', 0))
    if verdict is None:
        failed(data_dir, path, reason)
        return
    if verdict == 'OFF':
        skipped(data_dir, job['session_id'], job['project'], reason)
    else:
        with Queue(data_dir) as q:
            q.add(job['items'], job['project'], job['folder_id'], job['session_id'], 'postcompact', bool(job.get('server')), job.get('root'))
    path.unlink()


def run_job(data_dir, path):
    kept = json.loads(path.read_text(encoding='utf-8'))
    job = as_set_now(data_dir, kept)
    if job and job.get('kind') == 'compact':
        run_compact(data_dir, path, job)
        return
    transcript = Path(kept['transcript_path'])
    if job and not transcript.is_file():
        if 'name' in job or time.time() - path.stat().st_mtime > 86400:  # it waited, here or while another server was set
            lost(data_dir, job, 'the conversation is no longer on this computer')
        path.unlink()
        return
    if not job:
        if kept.get('kind') != 'compact' and transcript.is_file():
            with Queue(data_dir) as q:
                q.read_to(kept['session_id'], kept.get('end') or whole_lines(transcript))
        path.unlink()
        return
    size, still = -1, 0
    for _ in range(0 if job.get('paused') else 30):
        now = transcript.stat().st_size
        still = still + 1 if now == size else 0
        if still >= SETTLE_SECONDS:
            break
        size = now
        time.sleep(1)
    sid = job['session_id']
    with Queue(data_dir) as q:
        start = q.offsets.get(sid, [0])[0]
        noted = [i['title'] for i in q.items if i.get('session_id') == sid]
    if start == NEVER:
        path.unlink()
        return
    if start > transcript.stat().st_size:
        log(data_dir, f'{sid}: transcript is shorter than what was read; reading it from the start')
        start = 0
    start = unread_from(transcript, start, job.get('day', 0))
    # A silence began there, and the session goes on after it: that part is another job's.
    text, end, seen = conversation(transcript, start, job['end'] if job.get('paused') else None)
    if len(text) < MIN_CHARS:
        if not seen and end - start > 50_000:
            # A long unread part with no words in it: the transcript format may have changed.
            log(data_dir, f'{sid}: {end - start} bytes and no conversation text; not marked as read')
        with Queue(data_dir) as q:
            q.read_to(sid, 0)  # not as read: it is read with what is said next. But it is this server's from now on (talk_home)
        path.unlink()
        return
    if 'projects' in job:
        run_hub(data_dir, path, job, transcript, text, start, end)
        return
    if held_off(data_dir, job['project']):  # spec X40 D5: the role changed since the job was written
        with Queue(data_dir) as q:
            q.read_to(sid, end)
        path.unlink()
        return
    verdict, reason = gate(data_dir, job['project'], transcript, start, end, job.get('day', 0))
    if verdict is None:
        failed(data_dir, path, reason)
        return
    if verdict == 'OFF':
        skipped(data_dir, sid, job['project'], reason)
        with Queue(data_dir) as q:
            q.read_to(sid, end)
        path.unlink()
        return
    prompt = EXTRACT_PROMPT.format(project=named(job['project'])) + card(data_dir, job['project']) + (ALREADY_NOTED.format(titles='; '.join(noted)) if noted else '')
    out, reason = ask(prompt, text[-MAX_CHARS:])
    if out is None:
        failed(data_dir, path, reason)
        return
    with Queue(data_dir) as q:
        dropped = []
        q.add(items(out.splitlines(), job['project'], stop=False, dropped=dropped), job['project'], job['folder_id'], sid, 'stop',
              bool(job.get('server')), job.get('root'))
        if dropped:
            log(data_dir, f'{sid}: left out {len(dropped)} lines named as another project ({", ".join(sorted(set(dropped)))})')
        q.read_to(sid, end)
    path.unlink()


def run_hub(data_dir, path, job, transcript, text, start, end):
    """A hub folder's conversation (X34): the gate and the extractor once per project, with the one-project
    prompts word for word, keeping only the lines that name that project. A line that names no one is dropped
    here (decided 6 Dec 2026): in a hub there is no project it could default to. Nothing is queued until every
    project was read: a failure retries the whole job."""
    sid, found, counts = job['session_id'], {}, []
    with Queue(data_dir) as q:
        noted = [(i['project'], i['title']) for i in q.items if i.get('session_id') == sid]
    for p in job['projects'][:HUB_MAX_PROJECTS]:
        fetch_map(data_dir, p)
        if held_off(data_dir, p):  # spec X40 D5, read from the map just fetched
            counts.append(f'{p} capture off')
            continue
        verdict, reason = gate(data_dir, p, transcript, start, end, job.get('day', 0))
        if verdict is None:
            failed(data_dir, path, f'{p}: {reason}')
            return
        if verdict == 'OFF':
            skipped(data_dir, sid, p, reason)
            counts.append(f'{p} OFF')
            continue
        mine = [t for q_, t in noted if q_ == p]
        out, reason = ask(EXTRACT_PROMPT.format(project=p) + card(data_dir, p) + (ALREADY_NOTED.format(titles='; '.join(mine)) if mine else ''),
                          text[-MAX_CHARS:])
        if out is None:
            failed(data_dir, path, f'{p}: {reason}')
            return
        found[p] = [i for i in items(out.splitlines(), p, stop=False) if not i.get('unsure')]
        counts.append(f'{p} {verdict} {len(found[p])}')
    # The same facts queued for two projects is the error measured most: the project with the most lines keeps
    # them, a tie keeps none.
    full = {p: v for p, v in found.items() if v}
    if len(full) > 1:
        top = max(map(len, full.values()))
        keep = [p for p, v in full.items() if len(v) == top]
        log(data_dir, f'{sid}: hub, lines for {len(full)} projects; kept {keep[0] if len(keep) == 1 else "none (a tie)"}')
        full = {keep[0]: full[keep[0]]} if len(keep) == 1 else {}
    log(data_dir, f'{sid}: hub {"; ".join(counts) or "no project"}')
    with Queue(data_dir) as q:
        for p, v in full.items():
            q.add(v, p, None, sid, job.get('source', 'stop'), bool(job.get('server')), job.get('root'))
        q.read_to(sid, end)
    path.unlink()


def print_results(data_dir, projects):
    """Tell the AI how the last file uploads for these projects went, once: they are taken out of results.jsonl."""
    results = Path(data_dir) / 'results.jsonl'
    if not results.exists():
        return
    mine = []
    with results_lock(data_dir):
        rest = []
        for line in results.read_text(encoding='utf-8').splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            (mine if r.get('project') in projects else rest).append(r)
        if mine:
            write(results, ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rest))
    if mine:
        print(RESULTS_LINE.format(lines=' · '.join(
            f'{r["title"]} {SENT if r["ok"] else NOT_SENT}{": " + r["note"] if r["note"] else ""}' for r in mine)))


def local_items(q):
    """What waits on this computer for the user's answer: not the entries for the server's queue (spec X40 D6 D7)."""
    return [i for i in q.items if i.get('queue') != 'server']


def waiting_jobs(data_dir):
    """The jobs of todo/ and of uploads/, each with its file."""
    return [[{**read_json(f, {}), 'file': f} for f in sorted((Path(data_dir) / folder).glob('*.json'))] for folder in ('todo', 'uploads')]


def elsewhere(data_dir):
    """{address: (home, what waits in it)}, for every server but the one set. A conversation is named while it can be read:
    Claude Code removes it after a month. One too short to be read is not counted: nothing in it waits."""
    out = {}
    for url, d in homes(data_dir).items():
        if url == server():
            continue
        with Queue(d) as q:
            talks, files = waiting_jobs(d)
            for j in talks:
                if 'items' not in j and 'name' not in j:
                    j['name'] = talk_name(j)
                    if os.path.isfile(j.get('transcript_path', '')) and j['name'] != UNNAMED:
                        j['short'] = too_short(j['transcript_path'], q.offsets.get(j['session_id'], [0])[0], j.get('day', 0))
                    write(j['file'], json.dumps({k: v for k, v in j.items() if k != 'file'}))
            waits = [*(i for i in q.items if not i.get('synced')), *(j for j in talks if not j.get('short')), *files]
        if waits:
            out[url] = (d, waits)
    return out


def each(waits):
    """What waits, with the parts of one conversation as one."""
    return list({x['transcript_path'] if 'transcript_path' in x and 'items' not in x else id(x): x for x in waits}.values())


def names(titles):
    return ', '.join(f'“{t}”' for t in titles[:NAMES]) + (f' +{len(titles) - NAMES}' if len(titles) > NAMES else '')


KINDS = ('login', 'full', 'other')  # of causes, by what the person can do about it


def cause_kind(why):
    return 'login' if 'not logged in' in why.lower() else 'full' if 'limit_reached' in why else 'other'


def print_server_queue(data_dir, projects):
    """What this computer could not do for these projects: conversations not read, entries and files the server has not taken for
    over a day, what waits for another server, and what was given up on. Each cause is said once, at the first session start
    that sees it, and again only after it was over (said.json); what was given up on is taken out of lost.json as it is said."""
    now, here = time.time(), server()
    path, said = Path(data_dir) / 'lost.json', base_of(data_dir) / 'said.json'
    others, age = elsewhere(data_dir), lambda at: now - max(at, set_since(data_dir))
    with Queue(data_dir) as q:  # several windows open at once: one of them says it
        talks, files = waiting_jobs(data_dir)
        unread = [j for j in talks if j.get('why')]
        stuck = [{**x, 'why': x.get('why') or x.get('sync_error') or 'not tried yet'} for x in (
            *(i for i in q.items if i.get('queue') == 'server' and not i.get('synced') and age(i['at']) > 86400),
            *(j for j in files if j.get('why') and age(j.get('since', now)) > 86400))]
        causes = {f'{here} {what} {kind}': (line, [x for x in waits if cause_kind(x['why']) == kind])
                  for what, line, waits in (('talks', TALKS_LINE, unread), ('stuck', STUCK_LINE, stuck)) for kind in KINDS}
        lines = {}
        for cause, (line, waits) in causes.items():
            mine = [x for x in waits if projects & {x.get('project'), *(x.get('projects') or [])}]
            if mine:
                lines[cause] = line.format(n=len(each(mine)), why=mine[-1]['why'])
        lines.update({url: ELSEWHERE_LINE.format(n=len(each(waits)), theirs=url, ours=here) for url, (_, waits) in others.items()})
        with shared(data_dir):
            before = read_json(said, [])
            after = [c for c in before if c in others or (causes[c][1] if c in causes else ' ' in c)]  # another server's own causes stay
            after += [c for c in lines if c not in after]
            if after != before:
                write(said, json.dumps(after))
        gone = read_json(path, [])
        lost_here = [g for g in gone if projects & {g.get('project'), *(g.get('projects') or [])}]
        if lost_here:
            write(path, json.dumps([g for g in gone if g not in lost_here], ensure_ascii=False))
    for cause, line in lines.items():
        if cause not in before:
            print(line)
    for line, some in ((LOST_LINE, [g for g in lost_here if not g.get('talk')]), (LOST_TALKS_LINE, [g for g in lost_here if g.get('talk')])):
        if some:
            print(line.format(n=len(some), what='; '.join(
                f'{why}: {names([g.get("title") or "?" for g in some if g["why"] == why])}' for why in sorted({g['why'] for g in some}))))


def print_elsewhere(data_dir):
    """The same for the queue's list, which the user asked for: every time, and by name."""
    for url, (_, waits) in elsewhere(data_dir).items():
        waits = each(waits)
        titles = [t for x in waits for t in ([i['title'] for i in x.get('items') or []] or [x.get('title') or x['name']])]
        print(LIST_ELSEWHERE.format(n=len(waits), theirs=url, ours=server(), names=names(titles)))


def print_unsent(data_dir, projects):
    """For the queue's list: what was noted here for these projects and has not reached the server's queue, and the approved
    files that did not go up. True when there is any."""
    with Queue(data_dir) as q:
        waits = [x for x in (*(i for i in q.items if i.get('queue') == 'server' and not i.get('synced')), *waiting_jobs(data_dir)[1]) if x.get('project') in projects]
    if waits:
        why = next((w for x in waits if (w := x.get('why') or x.get('sync_error'))), 'ยังไม่ได้ลองส่ง')
        print(LIST_UNSENT.format(n=len(waits), why=why, names=names([x['title'] for x in waits])))
    return bool(waits)


def drop_elsewhere(data_dir, text):
    """`ทิ้งของที่รอ <address>`: the user's own words, for what waits for a server that is not the one set. True when it was that."""
    m = re.fullmatch(DROP_ANSWER, re.sub(POLITE + '$', '', text), re.I)
    if not m:
        return False
    url, (d, waits) = next(((u, w) for u, w in elsewhere(data_dir).items() if u.split('://')[-1].lower() == m.group(1).lower()), (None, (None, None)))
    if not waits:
        return False
    with Queue(d) as q:
        q.finish({x['id'] for x in waits if 'id' in x})
        index = d / 'index.json'
        known = read_json(index, {})
        for j in (x for x in waits if 'file' in x):
            if os.path.isfile(j.get('transcript_path', '')):
                q.read_to(j['session_id'], j.get('end') or whole_lines(j['transcript_path']))  # or that server's next session start would hand it back
            known.pop(j.get('queue_id'), None)  # and that server, asked again, would hand the file back
            j['file'].unlink(missing_ok=True)
        if index.exists():
            write(index, json.dumps(known, ensure_ascii=False))
    print(DROPPED_LINE.format(n=len(each(waits)), theirs=url))
    return True


def print_pending(waiting):
    if waiting:
        kinds = {}
        for i in waiting:
            kinds[i['type']] = kinds.get(i['type'], 0) + 1
        print(PENDING_LINE.format(n=len(waiting), kinds=', '.join(f'{k} {v}' for k, v in kinds.items())))


def hub_job(data_dir, hub, hook, part=None):
    """A job for the worker: this session's transcript, read from where it was left, for the hub's projects. `part`: as in stretch()."""
    sid, transcript = hook.get('session_id'), hook.get('transcript_path')
    on = hub_on(data_dir, hub['root'])
    if not plain(sid) or not transcript or not os.path.isfile(transcript):
        return
    if not on:
        if not part:  # at a silence the user may still say which: the session goes on
            # Held while no project was read here: never read later, when one is.
            with Queue(data_dir) as q:
                q.read_to(sid, whole_lines(transcript))
        return
    add_job(data_dir, sid, transcript, {'projects': on, 'server': not hub.get('local'), 'root': hub['root'], 'day': hub['day'], **(part or {})})
    start_extractor(data_dir)


def stretch(data_dir, talk, place, hook, part=None):
    """The session's end: what was said since the last reading goes to the worker, with the folder's files. And the same where a
    silence began (`part`, how far to read), when the user is back. `talk`: the home the conversation belongs to."""
    sid, transcript, server = hook.get('session_id'), hook.get('transcript_path'), not place.get('local')
    if place.get('hub'):
        hub_job(talk, place, hook, part)
        if plain(sid) and transcript:
            jobs = Path(talk) / 'hubfiles'
            jobs.mkdir(parents=True, exist_ok=True)
            write(jobs / f'{sid}-{time.time_ns()}.json', json.dumps({'session_id': sid, 'transcript_path': transcript, 'root': place['root'], 'server': server}))
            detach('hubfiles', data_dir)
        return
    detach('scan', data_dir, hook.get('cwd') or os.getcwd())
    if not plain(sid) or not transcript:
        return
    add_job(talk, sid, transcript, {'project': place['project'], 'folder_id': place['folder_id'], 'server': server, 'root': place['root'], 'day': place['day'], **(part or {})})
    start_extractor(data_dir)


def back_from_pause(data_dir, talk, place, hook):
    """The first message after a silence (H1 1.1): what came before it is noted now, as the window may stay open for days."""
    sid, transcript = hook.get('session_id'), hook.get('transcript_path')
    end = paused(transcript) if plain(sid) and transcript and os.path.isfile(transcript) else None
    if not end:
        return
    if any(read_json(f, {}).get('end', 0) >= end for f in (Path(talk) / 'todo').glob(f'{sid}-*.json')):
        start_extractor(data_dir)  # it waits already, for quota say: this may be the only window there is to try it again
        return
    with Queue(talk) as q:
        q.role_again(sid)
        held = q.offsets.get(sid, [0])[0]
    if held != NEVER and held < end:  # else read already: at another window's start, or before the silence
        stretch(data_dir, talk, place, hook, {'end': end, 'paused': True})


# A path in a tool's input or output: from the start of a word, or the whole of a quoted one (names with spaces).
PATH_WORD = re.compile(r"(?<![\w./~-])(~?/[^\s'\"`<>|;()]+)")
PATH_QUOTED = re.compile(r"[\"'](~?/[^\"'\n]+)[\"']")


WRITE_TOOLS = ('Write', 'Edit', 'MultiEdit')


def stamp(d):
    try:
        return datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp()
    except (KeyError, AttributeError, ValueError):
        return None


def session_files(transcript):
    """(time of the session's first message, every path its tools wrote, or named in a Bash command or any tool's
    output). A document a script made through Bash is seen only in the command or its output (measured on 100
    sessions, 7 Dec 2026)."""
    start, paths = None, set()
    with open(transcript, encoding='utf-8', errors='replace') as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            t = stamp(d)
            if start is None and t is not None:
                start = t
            content = (d.get('message') or {}).get('content') if isinstance(d.get('message'), dict) else None
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                text = ''
                if b.get('type') == 'tool_use':
                    i = b.get('input') or {}
                    if not isinstance(i, dict):
                        continue
                    if b.get('name') in WRITE_TOOLS and isinstance(i.get('file_path'), str):
                        paths.add(i['file_path'])
                    text = i.get('command') if isinstance(i.get('command'), str) else ''
                elif b.get('type') == 'tool_result':
                    c = b.get('content')
                    text = c if isinstance(c, str) else ' '.join(x.get('text', '') for x in c if isinstance(x, dict)) if isinstance(c, list) else ''
                for rx in (PATH_WORD, PATH_QUOTED):
                    paths.update(m.rstrip('.,:') for m in rx.findall(text))
    return start, paths


def map_root(data_dir, project):
    """The project's root folder id, from its cached map (the line put_item's folder_id is named on)."""
    f = map_file(data_dir, project)
    return root_in(f.read_text(encoding='utf-8')) if f.exists() else None


def root_in(text):
    m = re.search(r'^โฟลเดอร์ราก \(.*\): (\S+)$', text, re.M)
    return m.group(1) if m else None


def hub_files(data_dir, job):
    """Queue the files a hub session made or changed (PR 3.2), each for the project its folder is named after: a
    folder in its path is the slug of a project read in this hub, the deepest one if several are. Nothing else is
    offered (decided 7 Dec 2026): the hub holds personal notes and other clients' work beside the projects'.
    It looks at the newest MAX_FILES_PER_SCAN; when there are more, it says where it stopped, for the job's `below`:
    the next run goes on from there, with files as they were then."""
    root, transcript = job['root'], job['transcript_path']
    on = hub_on(data_dir, root) if not turned_off(root) else []
    if not on or not os.path.isfile(transcript):
        return None
    start, paths = session_files(transcript)
    found = {}
    for raw in paths:
        # Not realpath: a folder inside the hub may be a link to cloud storage, and its files are the work (review round 2).
        path = os.path.normpath(os.path.expanduser(raw))
        try:
            rel = os.path.relpath(path, root)
        except ValueError:  # Windows: on another drive
            continue
        parts = rel.split(os.sep)
        if rel.startswith('..') or any(x.startswith('.') or x in SKIP_DIRS for x in parts[:-1]) \
                or parts[-1].startswith(('.', '~$')) or not parts[-1].lower().endswith(FILE_TYPES):
            continue
        hits = [n for n, x in enumerate(parts[:-1]) if x in on]
        if not hits or any((Path(root, *parts[:n]) / BIND_FILE).exists() for n in range(1, len(parts))):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        if start is None or st.st_mtime < start - 60 or not 0 < st.st_size <= MAX_FILE_BYTES:
            continue
        # Titled by the path below the hub, as a bound folder's files are below their root: two files of one
        # project in different places (two folders holding the same tree) never become one attachment.
        found[path] = (st.st_mtime, parts[hits[-1]], '/'.join(parts), st.st_size)
    newest = sorted(((p, v) for p, v in found.items() if not job.get('below') or [v[0], p] < job['below']), key=lambda x: (x[1][0], x[0]), reverse=True)
    below = None
    if len(newest) > MAX_FILES_PER_SCAN:
        log(data_dir, f'hub files {job["session_id"]}: {len(newest)} files, queued the newest {MAX_FILES_PER_SCAN}')
        newest = newest[:MAX_FILES_PER_SCAN]
        below = [newest[-1][1][0], newest[-1][0]]
    # The maps first, outside the queue's lock: a fetch may wait on the server.
    roots = {}
    for p in {v[1] for _, v in newest}:
        fetch_map(data_dir, p)
        roots[p] = None if held_off(data_dir, p) else map_root(data_dir, p)  # spec X40 D5: no folder, not queued
    sent = read_json(Path(data_dir) / 'files.json', {})
    with Queue(data_dir) as q:
        for path, (_, project, title, size) in newest:
            folder = roots[project]
            if not folder:
                log(data_dir, f'hub files: no root folder known for {project}; {title} not queued')
                continue
            try:
                digest = sha256(path)
            except OSError as e:
                log(data_dir, f'hub files: {title} not read ({type(e).__name__})')
                continue
            if sent.get(f'{folder}\n{title}', {}).get('sha256') == digest:
                continue
            rel = f'{Path(root).name}/{title}'
            q.add_file({'path': path, 'title': title, 'size': size, 'sha256': digest, 'rel_path': rel, 'root': root}, project, folder,
                       server=bool(job.get('server')))
    return below


def hub_start(data_dir, hub, hook, switch):
    """Session start in a hub: which projects are read, the ones not asked about yet, and what waits. `switch`: the one capture is turned off with, if it is."""
    known = members(data_dir)
    with hub_state(data_dir, hub['root']) as h:
        new = [(p, n) for p, n in known if p not in h.projects]
        for p, _ in new:
            h.projects[p] = 'asked'
        on = [p for p, v in h.projects.items() if v == 'on'][:HUB_MAX_PROJECTS]
        off = [p for p, v in h.projects.items() if v == 'off']
    print(HUB_LINE.format(on=', '.join(on) or 'none yet', off=', '.join(off) or 'none'))
    if switch:
        print(OFF_LINE.format(**switch))
    if new:
        print(HUB_ASK_LINE.format(names=', '.join(f'`{p}` ({n})' for p, n in new)))
    print_results(data_dir, set(on))
    with Queue(data_dir) as q:
        print_pending([i for i in local_items(q) if i['project'] in on and i.get('session_id') != hook.get('session_id')])
    print_server_queue(data_dir, set(on))


def never_bound(here):
    """The home folder, one above it, or a drive's root: a binding there would cover every folder under it."""
    home = Path.home().resolve()
    return here == home or here in home.parents or here == Path(here.anchor)


def mark_offered(data_dir, here):
    f = base_of(data_dir) / 'offered.json'
    offered = read_json(f, [])
    if str(here) not in offered:
        f.parent.mkdir(parents=True, exist_ok=True)
        write(f, json.dumps([*offered, str(here)][-500:], ensure_ascii=False))


def command(data_dir, here, cmd):
    """The command the AI runs, in full: it knows neither this Python (often no `python3` on Windows), nor these paths, nor the server set."""
    return f'"{sys.executable}" "{os.path.abspath(__file__)}" "--server={server()}" {cmd} "{base_of(data_dir)}" "{here}"'


def offer_bind(data_dir, hook, capture):
    """Spec X40 C1: at the first message in a folder set up for nothing, for someone who can add to a project, offer
    once to bind it. Not at session start: the map hook runs beside this one, so its map is not cached yet."""
    here = Path(hook.get('cwd') or os.getcwd()).resolve()
    if not capture or never_bound(here) or str(here) in read_json(base_of(data_dir) / 'offered.json', []):
        return
    # Spec X40 C1: fetched only when there is no map yet (the map hook keeps it fresh), and briefly: this hook runs
    # on every message and has 10 seconds.
    which = os.environ.get('CLAUDE_PLUGIN_OPTION_PROJECT', '').strip() or 'default'
    f = Path(data_dir) / f'map-{which}.txt'
    if not f.exists():
        status, body = get_map(None if which == 'default' else which, seconds=3)
        if status == 200:
            cache_map(f, body)
    mine = [(p, n) for p, n, writes in projects(data_dir) if writes]
    if not mine:
        return  # not marked: asked once they are in a project they can add to
    mark_offered(data_dir, here)
    print(BIND_OFFER_LINE.format(root=here, names=', '.join(f'`{p}` ({n})' for p, n in mine), cmd=command(data_dir, here, 'bind')))


def set_bind(root, keys, drop):
    """Write .ctxsync.yml keeping the lines it already has (an `extract: off`, a comment): only `keys` change."""
    f = Path(root) / BIND_FILE
    try:
        lines = f.read_text(encoding='utf-8-sig').splitlines()
    except OSError:
        lines = []
    out, seen = [], set()
    for line in lines:
        key, sep, _ = line.partition(':')
        key = key.strip()
        if sep and key in drop:
            continue
        if sep and key in keys:
            if key not in seen:
                out.append(f'{key}: {keys[key]}')
                seen.add(key)
            continue
        out.append(line)
    write(f, '\n'.join(out + [f'{k}: {v}' for k, v in keys.items() if k not in seen]) + '\n')


def same_name(answer):
    """The full names (`<team>/<slug>`) to choose from, when the server refused a name two of the user's teams use; else []."""
    try:
        got = json.loads(answer)
        return [n for n in got['choices'] if isinstance(n, str)] if got['error'] == 'ambiguous_project' else []
    except (ValueError, KeyError, TypeError):
        return []


def run_bind(data_dir, args):
    """Spec X40 C2: `bind <data dir> <folder> (<slug> [folder_id] | --hub | --none) [--local] [--replace]`. Exit 1 with the reason
    when it refuses, so the AI says why."""
    def refused(why):
        print(f'crystix bind: {BIND_REFUSED[why]}')
        return 1
    def replaces(to):
        """Said, when this very folder is bound to something else and the user was not asked yet."""
        was = setting(str(here))
        if '--replace' in args or not was or bound_to(was) == to:
            return False
        print('crystix bind: ' + BIND_REPLACES.format(was='several projects (a hub)' if was.get('hub') else f'the project `{was["project"]}`'))
        return True
    rest = [a for a in args[1:] if a not in ('--local', '--replace')]
    if not args or not rest:
        return refused('usage')
    here, local = Path(args[0]).expanduser().resolve(), '--local' in args
    if never_bound(here):
        return refused('home')
    if rest[0] == '--none':
        mark_offered(data_dir, here)
        print(NOT_BOUND_LINE)
        return 0
    queue = {'queue': 'local'} if local else {}
    if rest[0] == '--hub':
        if replaces('hub'):
            return 1
        set_bind(here, {'hub': 'true', **queue}, drop=('project', 'folder_id'))
        seen(data_dir, binding(here), here)
        mark_offered(data_dir, here)
        print(HUB_NEW_LINE.format(root=here))
        return 0
    slug = rest[0]
    if not ctx_auth.access_token():
        return refused('login')
    status, text = get_map(slug)
    if status == 401:
        return refused('login')
    if status in (403, 404):
        return refused('member')
    if status == 400 and (names := same_name(text)):
        print(f'crystix bind: {BIND_SAME_NAME.format(names=", ".join(f"`{n}`" for n in names))}')
        return 1
    if status != 200:
        return refused('offline')
    # The server also finds a project by another spelling or an alias: the file and every hook use its own slug, behind
    # the team's when the user had to say which team.
    m = re.match(r'# แผนที่ Crystix: .+ \(([a-z0-9_-]+)\)$', text.splitlines()[0])
    slug = slug.lower().rpartition('/')[0] + '/' * ('/' in slug) + m.group(1) if m else slug
    folder_id = rest[1] if len(rest) > 1 else root_in(text)
    if not folder_id:
        return refused('root')
    if replaces(folder_id):
        return 1
    if folder_id == root_in(text):
        elsewhere_file(data_dir, slug, folder_id).unlink(missing_ok=True)
    cache_map(map_file(data_dir, slug), text)  # read by held_off and map_root; not before: what holds the folder as it is stays
    was = binding(here) or {}
    set_bind(here, {'project': slug, 'folder_id': folder_id, **queue}, drop=('hub',))
    seen(data_dir, binding(here), here)
    mark_offered(data_dir, here)
    with Queue(data_dir) as q:
        learn(data_dir, [folder_id])
        for i in q.items:  # the same folder by another name now: what waits from it is listed by that
            if was.get('folder_id') == folder_id and (i.get('project'), i.get('folder_id')) == (was['project'], folder_id):
                i['project'], q.changed = slug, True
    bound = binding(here)
    scan(data_dir, bound, queue=False)  # files from before the binding are not queued (they may be imported below)
    print(BOUND_NEW_LINE.format(root=here, project=slug, where=(BOUND_LOCAL if bound['local'] else BOUND_SERVER).format(project=slug)))
    lines = text.splitlines()
    setup = [l for l in lines if l.startswith('ตั้งค่า:')]
    if setup:
        print(SETUP_ASK_LINE.format(line=setup[0]))
    # Spec X40 C4: the files already here, offered once, for one project the user can add to.
    files = sorted(folder_files(data_dir, str(here)), reverse=True)[:MAX_FILES_PER_SCAN] if 'capture: off' not in lines else []
    if files:
        write(Path(data_dir) / 'import.json', json.dumps({'root': str(here), 'project': slug, 'folder_id': folder_id,
                                                           'at': int(time.time()), 'files': [p for _, p, _ in files]}, ensure_ascii=False))
        print(IMPORT_ASK_LINE.format(cmd=command(data_dir, here, 'import'), n=len(files)))
        for n, (_, path, size) in enumerate(files, 1):
            print(f'{n}. {os.path.relpath(path, here)} ({max(1, round(size / 1024))} KB)')
    return 0


def run_import(data_dir, args):
    """Spec X40 C4: `import <data dir> <folder> <numbers… | all>`: the chosen files of the list bind gave go up through
    the upload worker (converted, scanned for secrets), not through the queue: the user chose them in the chat."""
    def refused(why):
        print(f'crystix import: {BIND_REFUSED[why]}')
        return 1
    here = Path(args[0]).expanduser().resolve() if args else None
    job = read_json(Path(data_dir) / 'import.json', {})
    if not here or job.get('root') != str(here) or time.time() - job.get('at', 0) > 86400:
        return refused('import')
    files, words = job['files'], ' '.join(args[1:]).lower()
    if 'all' in words or 'ทั้งหมด' in words:
        chosen = files
    else:
        nums = [int(n) for n in re.findall(r'\d+', words)]
        if not nums or any(not 1 <= n <= len(files) for n in nums):
            return refused('picks')
        chosen = [files[n - 1] for n in dict.fromkeys(nums)]
    uploads = Path(data_dir) / 'uploads'
    uploads.mkdir(parents=True, exist_ok=True)
    for path in chosen:
        name = hashlib.sha256(path.encode()).hexdigest()[:12]
        write(uploads / f'import-{name}.json', json.dumps({'path': path, 'title': os.path.relpath(path, here),
                                                            'folder_id': job['folder_id'], 'project': job['project']}, ensure_ascii=False))
    (Path(data_dir) / 'import.json').unlink()
    detach('upload', data_dir)
    print(IMPORT_LINE.format(n=len(chosen)))
    return 0


def main(cmd, data_dir, session, stdin):
    if not data_dir:
        return
    hook = json.loads(stdin.read() or '{}') if cmd not in ('list', 'extract', 'scan', 'upload', 'hubfiles', 'sync') else {}
    bound = place = binding(hook.get('cwd') or os.getcwd())
    # A hub folder takes its own paths below; everything written for one bound project stays as it was.
    hub = bound if bound and bound.get('hub') else None
    if hub or cmd in ('extract', 'scan', 'upload', 'hubfiles', 'sync'):  # a worker's own folder says nothing
        bound = None
    # A bound folder known to be on another server than the one set: what is noted in it goes to that server's home and waits.
    here = home(data_dir)
    if cmd not in ('extract', 'scan', 'upload', 'hubfiles', 'sync'):
        day = seen(here, place, hook.get('cwd') or os.getcwd())
        if place:
            place['day'] = day
    data_dir = home(here, folder_server(here, bound['folder_id'])) if bound else here
    away = data_dir != here
    talk = talk_home(data_dir, hook.get('session_id'))
    # The capture option (X25). Claude Code passes it only once the user has set it (measured: unset
    # means no variable at all, whatever the manifest's default), so only an explicit false turns it off.
    capture = os.environ.get('CLAUDE_PLUGIN_OPTION_CAPTURE', '').strip().lower() != 'false'
    # Spec X40 D5: a project whose map says `capture: off` is held as the option holds it, without saying the option is off.
    held = bool(bound) and held_off(data_dir, bound['project'], bound['folder_id'])
    # `extract: off` holds the folder as the option holds the computer. Jobs from other folders go on.
    folder, option = bound or hub, capture
    off = OFF_OPTION if not option else OFF_FOLDER if folder and not folder['extract'] else None
    capture = not off and not held
    server = not (bound or hub or {}).get('local')

    if cmd == 'precompact':
        if bound and capture:
            with Queue(talk) as q:
                noted = [i['title'] for i in q.items if i.get('session_id') == hook.get('session_id')]
            # The extractor may have read this conversation already, if the session was resumed.
            print(INSTRUCTION.format(project=named(bound['project'])) + (ALREADY_NOTED.format(titles='; '.join(noted)) if noted else ''))

    elif cmd == 'postcompact':
        if hub and capture:
            # The compact prompt is written for one project: here the worker reads the part not read yet from the
            # transcript instead, once per project, as at the session's end.
            hub_job(talk, hub, hook)
            return
        if not bound or not capture:
            return
        dropped = []
        found, answered = parse(hook.get('compact_summary') or '', bound['project'], dropped)
        transcript, sid = hook.get('transcript_path'), hook.get('session_id')
        if not transcript or not os.path.isfile(transcript) or not plain(sid):
            return  # nothing to gate the items against, so none reach the queue
        end, day = whole_lines(transcript), bound['day']
        with Queue(talk) as q:
            q.role_again(sid)
            start, read_at = q.offsets.get(sid, [0, 0])
            # What a silence handed over is being read, or was after the last word: the summary was not told what was noted.
            meanwhile = any(read_json(f, {}).get('paused') for f in (Path(talk) / 'todo').glob(f'{sid}-*.json')) or read_at > (last_work(transcript) or (0, read_at))[1]
            if start != NEVER and (not answered or meanwhile or unread_from(transcript, 0, day) or was_skipped(talk, sid)):
                # And it covers all of it: also the days before the folder was bound, and what was not this project's. The
                # part not read yet is read from the conversation instead.
                add_job(talk, sid, transcript, {'project': bound['project'], 'folder_id': bound['folder_id'], 'server': server,
                                                'root': bound['root'], 'day': day, 'end': end, 'paused': True})
                start_extractor(data_dir)
                return
            if dropped:  # inside: the queue makes the data folder
                log(talk, f'{sid}: compact summary, left out {len(dropped)} lines named as another project ({", ".join(sorted(set(dropped)))})')
            # What the summary covered is not sent to the extractor again when the session ends.
            q.read_to(sid, end)
        if found and start != NEVER:
            # The gate needs a claude call, too slow for the hook: the worker runs it, then queues the items.
            todo = Path(talk) / 'todo'
            todo.mkdir(parents=True, exist_ok=True)
            write(todo / f'{sid}-{time.time_ns()}.json', json.dumps({
                'kind': 'compact', 'session_id': sid, 'transcript_path': transcript, 'project': bound['project'],
                'folder_id': bound['folder_id'], 'root': bound['root'], 'day': day, 'start': max(0, start), 'end': end, 'items': found, 'server': server}))
            start_extractor(data_dir)

    elif cmd == 'sessionend':
        sid = hook.get('session_id')
        if capture and (bound or hub):
            with Queue(talk) as q:
                q.role_again(sid)
            stretch(data_dir, talk, bound or hub, hook)
        elif bound or hub:
            if bound:
                scan(data_dir, bound, queue=False)
            if plain(sid):
                with Queue(talk) as q:
                    q.never(sid)

    elif cmd == 'bound':
        # For the map hook: the project this session's folder is bound to, or an empty line, and where the maps of the server set are kept.
        # And its folder, as it goes in an address: not one of another server's.
        print(bound['project'] if bound else '')
        print(here)
        print(urllib.parse.quote(bound['folder_id'], safe='') if bound and not away else '')

    elif cmd == 'extract':
        extract(data_dir)
        sync(data_dir)  # what the extractor just noted goes to the server's queue now, not at the next session

    elif cmd == 'scan':
        # Detached from SessionEnd, with the session's folder as the third argument.
        found = binding(session) if session else None
        if found and not found.get('hub'):
            there = home(here, folder_server(here, found['folder_id']))
            if not held_off(there, found['project'], found['folder_id']):
                scan(there, found)
        sync(data_dir)

    elif cmd == 'upload':
        extract(data_dir, 'uploads', run_upload)

    elif cmd == 'sync':
        sync(data_dir)

    elif cmd == 'hubfiles':
        # Detached from a hub's SessionEnd: a job each time, taken out once its files are queued.
        for f in sorted((Path(data_dir) / 'hubfiles').glob('*.json')):
            try:
                job = json.loads(f.read_text(encoding='utf-8'))
                below = hub_files(data_dir, job)
                if below:
                    write(f, json.dumps({**job, 'below': below}))
                    continue
            except Exception as e:  # one bad job must not hold the ones after it
                log(data_dir, f'hub files {f.name}: {type(e).__name__}: {e}')
            f.unlink(missing_ok=True)
        sync(data_dir)

    elif cmd == 'sessionstart':
        if bound and capture:
            if not away and map_root(here, bound['project']) == bound['folder_id']:
                learn(here, [bound['folder_id']])  # its server's own map names this folder
            scan(data_dir, bound)
            sweep(data_dir, {'project': bound['project'], 'folder_id': bound['folder_id'], 'server': server, 'root': bound['root'], 'day': bound['day']}, hook)
        elif hub and capture and hub_on(data_dir, hub['root']):
            sweep(data_dir, {'projects': hub_on(data_dir, hub['root']), 'server': server, 'root': hub['root'], 'day': hub['day']}, hook)
            if any((Path(data_dir) / 'hubfiles').glob('*.json')):
                detach('hubfiles', data_dir)  # the rest of many files
        elif hub and not capture and hook.get('session_id'):
            with Queue(talk) as q:
                q.never(hook['session_id'])
        elif bound:
            # Held with capture off: nothing from this time is offered or read once it is back on. By the role alone it is not
            # settled yet: the map kept is the last session's, and the map hook, beside this one, brings today's.
            scan(data_dir, bound, queue=False)
            if hook.get('session_id'):
                with Queue(talk) as q:
                    if off or hook['session_id'] not in q.offsets:
                        q.never(hook['session_id'], NEVER if off else HELD)
        # Jobs a closed laptop or a failed run left behind, from any folder. Uploads the user chose go on
        # whatever the option says; extraction waits until it is turned back on.
        if option and any((here / 'todo').glob('*.json')):
            start_extractor(data_dir)
        if any((here / 'uploads').glob('*.json')):
            detach('upload', data_dir)
        # Spec X40 D2 D4: what waits for the server's queue, and the files approved since. Not waited for.
        if (bound or hub) and server:
            detach('sync', data_dir)
        if hub:
            hub_start(data_dir, hub, hook, off)
            return
        if not bound:
            return
        line = BOUND_ELSEWHERE_LINE if held and elsewhere_file(data_dir, bound['project'], bound['folder_id']).exists() else BOUND_LINE
        print(line.format(**{k: bound[k] for k in ('project', 'folder_id')}))
        if off and not held:
            print(OFF_LINE.format(**off))
        print_results(data_dir, {bound['project']})
        with Queue(data_dir) as q:
            mine = [i for i in local_items(q) if i['project'] == bound['project'] and i.get('session_id') != hook.get('session_id')]
        print_pending([] if away else mine)
        print_server_queue(here, set() if away else {bound['project']})

    elif cmd == 'list':
        print_elsewhere(here)
        if away:  # its own things are among those
            print(LIST_EMPTY.format(project=bound['project']))
            return
        if hub:
            on = hub_on(data_dir, hub['root'])
            with Queue(data_dir) as q:
                mine = [i for p in on for i in local_items(q) if i['project'] == p]
            if server:
                for p in on:
                    print(SERVER_QUEUE_LINE.format(project=p))
            unsent = print_unsent(data_dir, on)
            if not mine:
                if not unsent:
                    print(LIST_HUB_EMPTY.format(on=', '.join(on) or LIST_HUB_NONE))
                return
            print(LIST_HUB_HEAD.format(n=len(mine)))
            for n, i in enumerate(mine, 1):
                if n == 1 or i['project'] != mine[n - 2]['project']:
                    print(f'-> {i["project"]}')
                print(f'{n}. [file] {i["title"]} ({i["body"]})' if i['type'] == 'file' else f'{n}. [{i["type"]}] {i["title"]}: {i["body"]}')
            path = shown_path(data_dir, session)
            if path:
                path.parent.mkdir(parents=True, exist_ok=True)
                write(path, json.dumps({'at': int(time.time()), 'hub': hub['root'], 'ids': [i['id'] for i in mine]}))
            return
        if not bound:
            print(LIST_UNBOUND.format(bind=BIND_FILE))
            return
        if server:
            print(SERVER_QUEUE_LINE.format(project=bound['project']))
        unsent = print_unsent(data_dir, [bound['project']])
        with Queue(data_dir) as q:
            mine = [i for i in local_items(q) if i['project'] == bound['project']]
        skip = Path(data_dir) / 'skipped.jsonl'
        recent = [x for x in map(json.loads, skip.read_text(encoding='utf-8').splitlines() if skip.exists() else [])
                  if x.get('project') == bound['project'] and x.get('at', 0) > time.time() - SKIPPED_SHOW_DAYS * 86400]
        if recent:
            print(LIST_SKIPPED.format(days=SKIPPED_SHOW_DAYS, n=len(recent), project=bound['project']))
            if recent[-1]['reason']:
                print(LIST_SKIPPED_REASON.format(reason=recent[-1]['reason']))
        if not mine:
            if not unsent:
                print(LIST_EMPTY.format(project=bound['project']))
            return
        print(LIST_HEAD.format(project=bound['project'], n=len(mine)))
        for n, i in enumerate(mine, 1):
            print(f'{n}. [file] {i["title"]} ({i["body"]})' if i['type'] == 'file' else f'{n}. [{i["type"]}] {i["title"]}: {i["body"]}'
                  + (LIST_UNSURE.format(project=bound['project']) if i.get('unsure') else ''))
        path = shown_path(data_dir, session)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            write(path, json.dumps({'at': int(time.time()), 'project': bound['project'], 'ids': [i['id'] for i in mine]}))

    elif cmd == 'prompt':
        text = ' '.join((hook.get('prompt') or '').split())
        kept = hub and not away and keep_answer(data_dir, hub, text)  # first: it may say what is not to be read
        if not bound and not hub:
            offer_bind(data_dir, hook, capture)
        elif capture:
            back_from_pause(data_dir, talk, bound or hub, hook)
        if drop_elsewhere(here, text) or away or kept:
            return
        path = shown_path(data_dir, hook.get('session_id'))
        if not path or not path.exists():
            return
        shown = json.loads(path.read_text(encoding='utf-8'))
        mine = shown.get('hub') == hub['root'] if hub else bound and shown.get('project') == bound['project']
        if not mine or time.time() - shown.get('at', 0) > ANSWER_MINUTES * 60:
            path.unlink()
            return
        got = answer(text, len(shown['ids']))
        if got is None:
            # Not a form the hook reads: the list stands for one more message, the answer typed again, and the
            # AI is told which words to suggest. It never sends on its own reading. After that the list goes,
            # so a later "ไม่ต้อง" said to something else cannot drop the queue.
            if shown.get('hinted'):
                path.unlink()
            else:
                write(path, json.dumps({**shown, 'hinted': True}))
                print(UNREAD_LINE)
            return
        chosen, elsewhere = got
        if shown.get('hinted') and not chosen:
            # The message after an unreadable one may answer what the AI asked in between: it only sends.
            path.unlink()
            return
        path.unlink()
        if bound and elsewhere in (bound['project'].lower(), named(bound['project']).lower()):
            elsewhere = None
        send_ids = {shown['ids'][n - 1] for n in chosen}
        with Queue(data_dir) as q:
            send = [i for i in q.items if i['id'] in send_ids]
            # To another project, only what was named moves; the rest of the list stays for later.
            dropped = 0 if elsewhere else q.finish(set(shown['ids']) - send_ids)
        files = [i for i in send if i['type'] == 'file']
        send = [i for i in send if i['type'] != 'file']
        # A file stays with the project it was queued for; naming that same project sends it.
        held = [i for i in files if elsewhere and i['project'].lower() != elsewhere]
        if held:
            print(FILES_ELSEWHERE_LINE.format(n=len(held)))
            files = [i for i in files if i not in held]
        if send and elsewhere:
            send = [{**i, 'project': elsewhere, 'folder_id': None} for i in send]
        if files:
            uploads = Path(data_dir) / 'uploads'
            uploads.mkdir(parents=True, exist_ok=True)
            for i in files:
                write(uploads / f'{i["id"]}.json', json.dumps({k: i[k] for k in ('path', 'title', 'folder_id', 'project')}, ensure_ascii=False))
            with Queue(data_dir) as q:
                q.finish({i['id'] for i in files})
            detach('upload', data_dir)
            print(FILES_LINE.format(n=len(files)))
        if not send and not files and not elsewhere:
            print(NONE_LINE.format(dropped=dropped))
        if send:
            print(SEND_LINE.format(dropped=dropped, n=len(send), json=json.dumps(
                [{k: i[k] for k in ('project', 'session_id', 'source', 'folder_id', 'type', 'title', 'body') if k in i
                  and (k != 'project' or not i['folder_id'])} for i in send], ensure_ascii=False)))

    elif cmd == 'posttool':
        if (hook.get('tool_name') or '').endswith('__review_queue'):
            # Spec X40 D4: a file approved in the chat goes up now; the worker asks the server what was approved.
            detach('sync', data_dir)
            return
        if away or (not bound and not hub):
            return
        try:
            text = ''.join(b.get('text', '') for b in hook.get('tool_response') or [] if isinstance(b, dict))
            results = json.loads(text)['data']['results']
        except (ValueError, KeyError, TypeError):
            return
        items = (hook.get('tool_input') or {}).get('items') or []
        done = set()
        for r in results:
            i = r.get('index')
            if isinstance(i, int) and 0 <= i < len(items) and (r.get('ok') or r.get('error') in DONE_RESULTS):
                fm = items[i].get('frontmatter') if isinstance(items[i], dict) else None
                if isinstance(fm, dict) and isinstance(fm.get('type'), str) and isinstance(fm.get('title'), str):
                    done.add(item_id(bound['project'], fm['type'], fm['title']) if bound else (fm['type'], fm['title'].strip().lower()))
        if hub and done:
            # A hub's items go to their own projects' roots: matched by type and title among the projects read here.
            # Known gap: two of those projects with the same queued type and title both leave on one send.
            on = set(hub_on(data_dir, hub['root']))
            with Queue(data_dir) as q:
                done = {i['id'] for i in q.items if i['project'] in on and (i['type'], i['title'].strip().lower()) in done}
        if done:
            with Queue(data_dir) as q:
                q.finish(done)


def keep_answer(data_dir, hub, text):
    """`เก็บ acme`, `ไม่เก็บ docs`, `เก็บ เมนูประจำฤดู`, `เก็บทั้งหมด`: which projects a hub is read for. True when it was one."""
    bare = lambda words: re.sub(POLITE + '$', '', words.lower())
    m = re.fullmatch(HUB_KEEP, bare(text))
    if not m:
        return False
    theirs, asked = members(data_dir), m.group(3)
    by_name = [p for p, n in theirs if bare(n) == asked]  # a name may end like a polite word: มูลค่า
    with hub_state(data_dir, hub['root']) as h:
        every = [*{*(p for p, _ in theirs), *h.projects}]
        names = every if asked in ('ทั้งหมด', 'all') else [asked] if asked in every else by_name if m.group(2) and len(by_name) == 1 else []
        for n in names:
            h.projects[n] = 'off' if m.group(1) else 'on'
    if names:
        print(HUB_SET_LINE.format(state='not read' if m.group(1) else 'read', th_state='ไม่ถูกอ่าน' if m.group(1) else 'ถูกอ่าน',
                                  names=', '.join(sorted(names))))
    elif by_name or theirs and m.group(2) and len(asked) <= NAME_CHARS:
        # A name, by the look of it. Without a space it is as likely a sentence ("put the menu away"): the AI sees which.
        print(HUB_UNKNOWN_LINE.format(names=', '.join(f'`{p}` ({n})' for p, n in theirs)))
    return bool(names)


def plain_answer(text, count):
    """The plain words of an answer (PICK, NUMBER_WORDS, EVERY, AND) as the numbered form. The `ไป <project>` /
    `to <project>` at the end is left as typed, so a slug holding "and" or "first" is not read as a number."""
    to = re.search(r'\s*(?:ไป(?:ที่)?\s*|(?<![a-z])to\s+)[a-z][a-z0-9_-]*$', text)
    head, tail = (text[:to.start()], to.group()) if to else (text, '')
    head = head.translate(str.maketrans('๐๑๒๓๔๕๖๗๘๙', '0123456789'))
    head = re.sub(EVERY, 'หมด', head)
    word = lambda w: count if w in LAST_WORDS else NUMBER_WORDS.get(w) or int(w)
    words = '|'.join((*LAST_WORDS, *NUMBER_WORDS))
    head = re.sub(r'ข้อ\s*(?:ที่)?\s*หนึ่ง', ' 1 ', head)  # ข้อหนึ่ง is the first; อันหนึ่ง is "one of them"
    head = re.sub(PICK + f'({words}|\\d+)', lambda m: f' {word(m.group(1))} ', head)
    english = '|'.join(w for w in (*LAST_WORDS, *NUMBER_WORDS) if w.isascii())
    head = re.sub(rf'(?<![a-z])the\s+({english})(?:\s+one)?(?![a-z])', lambda m: f' {word(m.group(1))} ', head)
    while (m := re.search(rf'(?<=\d)\s+and\s+(?:the\s+)?({english})(?:\s+one)?(?![a-z])', head)):  # `the first and third`
        head = head[:m.start()] + f', {word(m.group(1))} ' + head[m.end():]
    head = re.sub(rf'(?<=\d)\s*{AND}\s*(?=\d)', ',', head)
    head = re.sub(r'(?:(?<=\d)|(?<=หมด))\s*(?:พอ|แค่นั้น|แค่นี้)\s*$', '', head.strip())  # ส่งทุกอันพอ is ส่งหมด
    return ' '.join(head.split()) + tail


def answer(text, count):
    """(numbers chosen, 1-based; another project's slug or None) for an answer to the list; ([], None) for
    none; None when it is not such an answer."""
    text = re.sub(POLITE + '$', '', plain_answer(re.sub(POLITE + '$', '', text.lower()), count))
    if re.fullmatch(NONE, text):
        return [], None
    if re.fullmatch(ALL, text):
        return list(range(1, count + 1)), None
    but = re.fullmatch(ALL_BUT, text)
    m = but or re.fullmatch(SOME, text)
    if not m:
        return None
    nums = {int(x) for x in re.findall(r'\d+', m.group(1))}
    if not nums or any(n < 1 or n > count for n in nums):
        return None
    if but:
        return [n for n in range(1, count + 1) if n not in nums], None
    return sorted(nums), m.group(2)


if __name__ == '__main__':
    try:
        sys.argv = ctx_auth.take_server(sys.argv)
        args = sys.argv[1:] + ['', '', '']
        if args[0] in ('bind', 'import') and args[1]:
            # Run by the AI, not a hook: it fails with its reason and exit 1, so the AI tells the user.
            Path(args[1]).mkdir(parents=True, exist_ok=True)
            # Not through run.sh, so not under its PYTHONUTF8: Thai on a cp1252 or cp874 console must still print, and
            # the upload worker and converter started from here get it as a hook-run one does.
            os.environ['PYTHONUTF8'] = '1'
            for stream in (sys.stdout, sys.stderr):
                stream.reconfigure(encoding='utf-8', errors='backslashreplace')
            sys.exit((run_bind if args[0] == 'bind' else run_import)(home(args[1]), sys.argv[3:]))
        main(args[0], args[1], args[2], sys.stdin)
    except Exception as e:  # a hook must never break the session; the reason goes to stderr
        print(f'crystix capture: {type(e).__name__}: {e}', file=sys.stderr)
        if sys.argv[1:2] in (['bind'], ['import']):
            sys.exit(1)
