# Optional Offline Meme Encyclopedia (`memes.db`)

To keep this Git repository lightweight, the ~16 MB prebuilt offline meme database (`memes.db`) is excluded from version control.

- Without `memes.db`, `MemeWikiService` starts cleanly with an empty local SQLite table and still supports interactive meme teaching.
- If you want the full prebuilt offline encyclopedia, copy `memes.db` from a GitHub Release package into either:
  - `app/plugins/memewiki_assets/memes.db`, or
  - `<data_dir>/memewiki/memes.db`
