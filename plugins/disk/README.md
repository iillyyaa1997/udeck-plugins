# Disk

How much room is left on this Mac, how fast the used space grows and where it
goes. It warns when space runs low — and earlier, when something keeps growing
while there is still plenty of room. It deletes nothing.

## What the card shows

The card draws as much as its size allows:

* **2×1** — free space and a bar.
* **3×2 and a mini window** — used space, growth this week, and the one thing
  that matters most: what is leaking, how long the space lasts, or that
  nothing grows.
* **4×3, the default** — growth for a day and a week, how long the space lasts
  at this rate, and the three places that grew the most.
* **6×5 and larger, a tab or a window** — what fills the disk, used space over
  the week, and a table of every place's size and growth.

**Growth** is how much the used space grew: plus is more used, minus is freed.
Once an hour one pass counts what lies where — Docker's disk, tart's virtual
machines (by their real blocks: clones share them), project folders, chat
logs, applications, app data, caches and temporary files, the rest of the home
folder — and every byte lands in exactly one place. What no place holds
(system volumes, folders a user cannot read, swap) is «System and other», so
the places add up to the whole disk and the growth of the places to the
growth of the disk.

**Leaking** — a place that grew every day for 3 days running, or by 10 GB in a
week (both are settings). The card turns yellow and one notification says
which place, even with plenty of room left.

**Low on space** — under 30 GB free the card is yellow and one notification
comes; under 10 GB it is red and one more comes. The notification goes away by
itself once there is room again.

Growth and «lasts» need history: a day of watching for a day's growth, a week
for a week's. Until then the card says so.

## What it needs and what it runs

`/usr/bin/python3`, which comes with the Xcode Command Line Tools. The plugin
reads free space every minute (`statvfs`) and walks the folders above once an
hour at low priority (nice 10, throttled disk reads) — about two minutes on a
home folder of two million files. It runs `open` for one button, «macOS
Storage». It keeps its history — free space every 10 minutes and the places
every hour, for 8 days — in `UDECK_CACHE_DIR`, and writes nothing else.

## Permissions

* `read` — the home folder, `/Applications`, `/private/tmp` and this user's
  folder under `/private/var/folders`: to count what lies where. Only sizes are
  read, never contents.
* `exec` — `open`, for the «macOS Storage» button.

## Settings

| Setting | Default |
|---|---|
| Low on space below, GB | 30 |
| Almost full below, GB | 10 |
| Leaking: growth in a week, GB | 10 |
| Leaking: days of growth in a row | 3 |

## Licence

Apache-2.0, copyright Ilya Volkov — see [LICENSE](LICENSE).
