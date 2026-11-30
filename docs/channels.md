# Splitting the assistant across channels

A local model has a small context window. Every message, the assistant's prompt carries the tools,
instructions and live info for every skill, plus recent chat. When work planning, personal planning
and coding agents share one channel, each crowds out the others.

Give each area its own Discord channel and it gets:

- **its own chat history.** Talking about dinner in #personal doesn't push your work thread out of #work's prompt.
- **only the skills it needs.** Tools, guides and live context for the other areas stay out of the prompt.
- **its own notifications.** Reminders, check-ins and reports go where they belong.

| Channel | Setting | What it handles | Skills hidden (default) |
|---|---|---|---|
| #little-buddy | `CHANNEL_ID` | coding agents, general questions | `planner`, `checkins` |
| #work | `WORK_CHANNEL_ID` | work items, the daily work check-in | `delegate`, `web` |
| #personal | `PERSONAL_CHANNEL_ID` | personal and social items, the morning digest | `delegate`, `checkins` |

Memories (facts and notes about you) are shared by every channel. Only the relevant ones go into a
prompt, so they don't need splitting.

## Setup
1. In your Discord server create two text channels, e.g. `#work` and `#personal`. The bot needs
   *View Channel*, *Send Messages* and *Read Message History* in them (it has these if it can post in #little-buddy).
2. With Developer Mode on (Settings > Advanced), right-click each channel > **Copy Channel ID**.
3. Add them to `.env`:
   ```
   WORK_CHANNEL_ID=123...
   PERSONAL_CHANNEL_ID=456...
   ```
4. `sudo systemctl restart little-buddy`. The log lists each channel and which skills it hides.

## Where things go
- **Planner reminders:** work items go to #work, everything else to #personal.
- **Morning digest:** your personal agenda goes to #personal. On work days with work items, a separate
  work agenda goes to #work.
- **Work check-in:** goes to #work. Reply there or use `!update`.
- **Coding tickets:** started, retried and finished reports all go to #little-buddy.
- **Scheduled jobs** ("every Friday ask how the week went"): reply in the channel where you asked for them.
  Jobs made before the split reply in #little-buddy.
- **Commands** work everywhere. `!agenda`, `!week` and `!digest` show the channel's own area (`all` for
  everything), and `!reset` clears only that channel's history.

## Notes
- If only one area channel is set, the rest stay in #little-buddy, which then keeps the planner.
- DMs act like #little-buddy.
- To change what a channel sees, set `WORK_CHANNEL_SKILLS_OFF`, `PERSONAL_CHANNEL_SKILLS_OFF` or
  `MAIN_CHANNEL_SKILLS_OFF` to a comma-separated list of skill names (`!skills` lists them). Skills you
  add yourself show up in every channel unless you hide them.
- `!status` in a channel shows that channel's context budget.
