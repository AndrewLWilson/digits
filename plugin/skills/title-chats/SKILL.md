---
name: title-chats
description: Suggest and, once approved, set dashboard titles for the Claude Code chats in the ten ai-agents windows from what each one is working on. Use when the user says "title the chats", "update the titles of all the chats", "what is each chat working on" or "/digits:title-chats [environment...]".
user-invocable: true
---

# Title chats

Usage: `/digits:title-chats [environment...]` (no names means all ten; by default only untitled chats get a suggestion, `all` re-titles every chat)

A chat sets its own title with `digits-title` once its task is clear, but a chat
that never did, or one whose title was lost, shows only its environment name.
This skill suggests titles from each chat's own requests; nothing changes until
the user approves.

## Steps

1. Run `ai-agents --titles [environment...]` once. For every Claude Code chat it
   prints the state, the current title and the first and latest typed
   requests; it changes nothing.
2. For each untitled chat (or every chat, when asked), write a title of three to
   six plain words that names the current task, weighting the latest request
   over the first. Keep private names, customer names and secrets out of
   titles. Leave a chat with no requests untitled unless the user says
   otherwise.
3. Ask for approval in one batched ask: one table of environment, current title
   and suggested title, with options to apply all, apply with edits, or cancel.
4. Apply only the approved titles, one command per chat:
   `digits-title --env <environment> "<title>"`. This also saves the title
   with the chat's session, so it returns when the conversation is resumed.
5. Report in one or two lines which titles were set. Quote any error line
   exactly.

Never type into a chat's pane to make it set its own title, and never retitle
a chat the user did not include.
