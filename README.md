
# Media Alignment Tool

![Media alignment tool main page](docs/imgs/index.png)

This tool is counterpart to the 9/11 Archived Media Timeline, a project assigning photos and videos taken on September 11th, 2001 a time on a single shared clock. The results are published as a [spreadsheet timeline](https://docs.google.com/spreadsheets/d/1XIr24ADfU42ToQbcBvuYs04FEsR-CwNUKvMUPmKilaA/edit). The methods used to align these untimed photos and videos are outlined in this [methodology document](https://docs.google.com/document/d/11i7QIleIxCARM8dquBXeb8tidoIERATp77IV8k6WF6c/edit).

Python standard library + ffmpeg is enough to run the tool, but Pillow is highly recommended (for photo EXIF, thumbnails, and other quality-of-life features).

By default the dataset used is pulled from the spreadsheet linked above, and all edits and additions are saved locally to separate CSV files. **The photos and videos in the dataset are available on the [Internet Archive](https://archive.org/download/2001-09-11_synchronised-media-repository/2001-09-11_synchronised-media-repository/).**

Find the [video installation and usage guide here](https://www.youtube.com/watch?v=tgptI6CEUrE).

## Contents

1. [Quick start](#1-quick-start)
2. [Premise](#2-premise)
3. [Workflow](#3-workflow)
4. [Hotkeys](#4-hotkeys)
5. [Time blocking](#5-time-blocking)
6. [Exporting](#6-exporting)

## 1. Quick start

1. Select **Download ZIP** in the dropdown menu above and extract the ZIP file into a chosen location.
2. Install Python and FFmpeg. Add both to PATH.
3. Run `pip install Pillow`.
4. Set up `config.json`, the minimum required:

   ```json
   {
     "media_root": "D:\\",
     "aligned_csv": "data/08-46_09-03_aligned.csv",
     "unaligned_csv": "data/08-46_09-03_unaligned.csv",
     "aligned_sheet_url": "https://docs.google.com/spreadsheets/d/1XIr24ADfU42ToQbcBvuYs04FEsR-CwNUKvMUPmKilaA/edit?gid=0#gid=0",
     "unaligned_sheet_url": "https://docs.google.com/spreadsheets/d/1XIr24ADfU42ToQbcBvuYs04FEsR-CwNUKvMUPmKilaA/edit?gid=977617412#gid=977617412",
     "assigned_by": "yourname"
   }
   ```

   The directory in `media_root` replaces the leading `*` in the main spreadsheet's **Local Backup** column (`*\2001-09-11_...\clip.mp4` becomes `D:\2001-09-11_...\clip.mp4`).

   Write your handle in `"assigned_by"`, and add local backups for `"aligned_csv"` and `"unaligned_csv"` which are used in the event that the main spreadsheet does not load. These are never modified by the tool.

5. Run `python server.py` in the parent directory. It will open on http://127.0.0.1:8765/.

## 2. Premise

- A photo or video is collectively referred to as a **clip**.
- A **reference** is a clip that already has a time (from the aligned sheet). References play together on one clock, so you can compare several instances of the same moment.
- A **target** is a clip with no time yet (from the unaligned sheet, plus anything you add in the tool). You scrub the references to a moment that matches the target, and press `Enter`, which means "this frame of the target occurs at this time" and marks it as aligned.
- Before aligning, a target can be **time blocked** which narrows the search window using broad events (like smoke progression), to make it easier to search where it can actually take place.
- Each operator's clips form a numbered **series** (`JDoe-001`, `JDoe-002`...), which, unless overwritten, bounds every clip in the series to the same operator's adjacent clips.
- Everything you do is saved automatically in `work/`.

## 3. Workflow

1. Start the tool with `python server.py` in the parent folder.
2. Open a target via the Targets `T` menu, or scroll through each target clip with the arrow buttons or `N` / `M`, or scroll through each operator's clips with `Shift+N` / `Shift+M`. Upload clips via **Import ▾**, then select **Photos...** or **Video...** and follow the dialogue. A single video with multiple segments can be cut from within the upload menu.
3. Optionally create a Time block `B` for the entry. All uploaded clips require at least a broadest uncertainty.
4. Choose references `R`: filter by text, camera side, tower face, viewing angle, time range, and whether they overlap the target's window or the marker on the timeline.
5. Scrub along the timeline to the moment in the references that matches the target. Pressing `I` logs a candidate time without committing to it. For precise movement, hold `Shift` with `,` `.` to move only the references frame-by-frame to fine-tune an alignment (`Shift` with `Z` `X` moves only the target instead). For a video, press `L` to link the target clock to the reference clock and check by playing both.
6. `Enter` opens the Align here dialogue to fill in the alignment notes. For a video it automatically calculates the clip's start time from the frame of the clip's appearance in the reference. `Ctrl+Enter` saves and moves to the next unaligned clip.
7. At any point press **Export** to see the CSVs and open their folder.

## 4. Hotkeys

These keys are listed in the window that **? Keys** opens, located furthest right on the header bar. Press `#` to show/hide the hotkeys specific to each open panel in its top right corner. Most buttons list their hotkey beside them by default.

| Key | Action |
|---|---|
| **Playback and references** | |
| `←` `→` | **Tap** = jump ±1 s. **Hold** = play backward / forward while held, without skipping frames. (`Space` plays / pauses.) |
| `↑` `↓` | Jump ±10 s |
| `,` `.` | Step one frame back / forward (frame length of the expanded clip, else the first video) |
| `Space` | Play / pause |
| scroll over references | Playback speed, 0.25× steps up to 10× (shown in the reference toolbar) |
| `R` | Choose reference clips |
| click a reference | Expand it (click again to restore the grid) |
| **Targets** | |
| `T` | Target list |
| `N` / `M` | Previous / next target: an operator's clips in order, then on to the next operator (rolls round). `Shift`+`N`/`M`, or Shift+click on the ‹ › buttons, jumps to the previous / next operator (their first unaligned clip). After you align a clip you go to the operator's next unaligned one; once all of theirs are aligned you stay on the last clip. |
| `Enter` | Mark target as aligned at the playhead → Align here |
| `B` | Time block the target |
| `I` | Add / remove a candidate alignment mark at the current frame |
| `G` | Jump to the start of the target's time window (or to the aligned time, once aligned) |
| `E` | Edit the target's operator, source, location, coordinates and broadest uncertainty |
| Remove | Button under the target: removes a clip from the pool (confirms first) |
| wheel / drag on target | Zoom / pan the target (view only). Double-click or `0` resets. |
| **Video targets** | |
| `V` | Play / pause the target video (when linked: play / pause everything) |
| `A` `D` · `Q` `W` | Scrub the target back / forward 1 s · 10 s. When the target is linked to the references (aligned videos are, automatically) they move together. Hold `Shift` to move only the target against the references (same step size). |
| `Z` `X` · `,` `.` | One frame back / forward: `Z` `X` on the target, `,` `.` on the references. When linked, both move together. Hold `Shift` with them to move **only** that side (the other stays put). The seek bar does the same when dragged with a modifier held. |
| `L` | Link / unlink the target to the reference clock. Unaligned: links at its current frame, then use the modifier keys above to slide one side against the other until the picture matches. Aligned: links at the saved alignment (done automatically when the clip opens); press again to unsync. `Enter` then saves "this frame = this time" and works out the clip's true start. |
| `P` | Path: show / hide the map for the videographer's waypoints (videos) |
| **General** | |
| `#` | **Show or hide the key hints** (also remembered): shows the relevant keys in the corner of the target box, the reference area, the timeline and each menu |
| `Esc` | Close dialog / un-expand |

## 5. Time blocking

![Time blocking interface](docs/imgs/timeblock.png)

Before a clip has been aligned to a precise time, it can be bounded to a smaller window of time where it could occur based on the broad characteristics visible in the clip. The time blocking interface in the tool provides multiple different ways to do this.

- **Marking visible events** - A diagram of each face (opened using the tabs) displays a number of markers which can be selected to mark the visible activity at that region (clear/nothing there, smoke, fire, or unsure). You can fill these in any order and do not have to use every marker. The helper also shows a blinking marker, which will guide you through the most efficient events to add in order to reduce the window most efficiently.
- **Selecting the timeline** - selecting any moment along the timeline will automatically fit to the range that shares that moment's visual characteristics. The visual preview provides an example image of that moment so it can be quickly compared to the target clip. Pressing `Shift`+`LMB` will select multiple ranges.
- **Entering manually** - An expandable window allows the range to be set by hand, choosing whether the bound is between, before, after, or around an entered window. Selecting "around" requires only one time to be entered, such as occurring around an impact time or building collapse.



## 6. Exporting

The tool never writes to the sheet. Instead, after every change it writes to these files in `work/` which can be opened via the **Export** button in the header:

| File | For |
|---|---|
| `newly_aligned.csv` | clips aligned in the editor which are ready to add to the main sheet |
| `revised_aligned_rows.csv` | sheet clips that were unlocked and changed. The first three columns (operator, start time and reference of the clip as it is on the sheet) are for finding the clip |
| `new_unaligned_rows.csv` | clips that were added through the editor but have not been aligned, to be added to the unaligned sheet |
| `unaligned_rows_to_remove.csv` | the unaligned-sheet rows that have since aligned, to be deleted from the unaligned sheet |
| `sheet_replacements.csv` | the find-and-replace list for the `$TAG$` placeholders, with the operator and times of each clip so you can check it is the right one (adding new entries shifts each operator's reference tag, so perform the find-and-replace at the end and make sure it is correct before committing) |

The tool automatically detects clips that have been added to the sheet and hides them from the local list.

## License

MIT, see [LICENSE](LICENSE).
