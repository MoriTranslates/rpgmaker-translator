# Changelog

All notable user-facing changes to RPG Maker Translator are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The release workflow publishes the section whose heading matches the pushed tag
(`## [1.2.3]` for tag `v1.2.3`) as the GitHub Release notes.

## [Unreleased]

### Added
- TyranoScript games packed with Electron (`resources/app.asar`) can be opened. The app offers to unpack the archive into `resources/app`, checks every file against the archive's checksums, and keeps the original as `app.asar.bak`. To undo it, delete the `app` folder and rename `app.asar.bak` back to `app.asar`.
- A popup warns when part of the local model is running on the CPU because it doesn't fit in graphics memory, which makes translation much slower. It says how much is on the CPU and how to fix it (usually lowering Parallel workers to 1). It appears after the model loads, or during a batch, where you can choose "OK, Keep Going" or "Stop Translation" (the batch carries on until you choose). It shows once per model and Workers setting.

- TyranoScript: a **Translate Names** step before the dialogue. These games have no database, so the glossary stayed empty and the model spelled a name differently from line to line (one game had Masaru/Katsu and Mizuki/Miharu/Miki). The app now collects every speaker, plus names the dialogue uses with kun/chan, translates them first and opens the Speakers and Narrator picker, where you check names and genders together. The names then go into the glossary for the dialogue. Projects saved earlier get the names the next time you open them.

### Changed
- Speakers and Narrator (all engines): the speakers' names are translated before the picker opens, so you no longer pick he/she for a name you can't read. English names can be corrected in the picker and go into the glossary. Before the first batch, the guessed genders are already filled in for you to check. The guess now also looks at what others call the character (くん or ちゃん).

### Fixed
- Translate All did nothing but say "already translated" when the names or database were done and only dialogue was left.
- TyranoScript: export failed with an error after resuming a saved project without re-reading the game.
- TyranoScript: a translated line that starts with `*`, `@`, `;` or `#` (such as `*Pfft*`) disappeared in the game, because the engine reads it as a label, command, comment or speaker.
- TyranoScript: the name box stayed in Japanese for speakers the game doesn't define as characters.
- TyranoScript: dialogue lines that start with `[wait]`, `[delay]`, `[resetdelay]` or `[er]` were skipped and stayed in Japanese. These tags are now also protected inside a line, like `[r]` and `[p]`.
- TyranoScript: system messages (such as "return to title?") are now found in newer games, whose `tyrano/lang.js` writes its keys without quotes. Messages with escaped quotes or line breaks are read and written correctly.
- TyranoScript: on-screen labels (`[ptext]`) were translated but never written to the game.
- TyranoScript: speaker tags with a space in them (`#山田 太郎`) were treated as dialogue. They are now speaker names.
- Apply Glossary no longer lowercases titles and sentence starts when a glossary term is lowercase ("magic" turned "Magic Swordsman" into "magic Swordsman"), and finds short names that happen to be part of another word ("Ai" in "said").
- Scan Translated Game and Build from Translations add their terms to this project's glossary. They used to go into the general glossary, so one game's names were applied to every other game.

## [1.3.0] - 2026-11-26

### Changed
- Default prompt v3, from the mistakes found in a full review of one game, where about 1 line in 5 was wrong even though every automatic check passed. New rules: keep every negation (ない, ではない, わけじゃない...), which models dropped at the end of long sentences and so reversed the meaning; keep comparisons ("bigger than mine"); させる (make or let) and られる (passive) keep who does what; in dialogue the listener is "you", never "he" or "she"; and a speaker's body is their own. Two batch examples now show a kept negation and a kept comparison. If you never edited your prompt, it updates to v3 automatically (for every language and engine); edited prompts are left alone.

### Added
- Translate > Redraw Buttons: new English buttons for games that draw their text into button images, such as picture choices (img/choices/C_はい.rpgmvp) and menu buttons. The tool groups the buttons by style (same size and look), makes one new blank button per style in the same colours and frame, and writes the English on it in the same text style (fill and outline colours), centred, shrunk or wrapped to fit. The Japanese comes from the file name, or from OCR with a model that can read images (such as qwen3.5:9b). English already printed on a button (会話 -talk-) is used as its English, and a button that is already English only is left unticked. "Translate empty" fills the rest with the AI; every cell can be edited, and labels can be saved to and loaded from a CSV. The table shows the original and the new button side by side. Writing keeps each original in img_original/ (so patches pick the new buttons up), writes through a checked temporary file, and buttons that were already replaced start unticked. Labels are saved in the project. Steps: "1. Read and translate" (OCR, then short button labels: the model is told it is translating a button, so it answers "Keep helping me" rather than a long sentence), check and edit the table, then "Continue: make buttons", which asks before writing anything. The image model is picked in the dialog (installed Ollama models that can read images, qwen3.5:9b preferred) and doesn't change your main model. Styles that don't look like buttons (scene thumbnails, status screens) are listed last and start unticked. The Translation Wizard shows "Buttons detected" when a game has sets of button images with Japanese text, with a button that opens Redraw Buttons; the check reads only file names and image sizes, so it is instant.
- Patches now include the images you translated. Every image that Translate Images wrote into the game (the original is kept in img_original) and that now differs from its original goes into the patch zip at its real img path, already encrypted the way the game expects. The game's other images are never included. An install package can't carry images whose names aren't plain ASCII, such as Japanese button names like C_はい.rpgmvp, because install.bat would need them; those are left out, and the export result and README say which ones. The Drop-in Patch includes them all.
- Translate > 6. Review with AI: a model reads each scene with the Japanese and the current English side by side, plus a character sheet (names, genders, narrator), and proposes fixes only for lines that are wrong: meaning (dropped negations, reversed lines), wrong person or point of view, missing or invented text, broken English, romanised sound effects. You choose the scope (all translated lines, only suspect lines, or the lines shown in the table), watch the progress and can stop at any time. Then you get a table of proposed fixes with the reason for each, tick the ones you want, and press Apply. Every fix is checked first: it must land on the line it was written for (Japanese and English unchanged since the request), keep every control code in the same order, the quote marks and leading blank lines, contain no Japanese, control or invisible characters, and fit the message box. Fixes that fail are shown with the reason and can't be applied. Lines marked Reviewed are never sent or changed; a fix also updates identical copies of the line with the same speaker and field; Undo works; the game gets the fixes on the next Export to Game. Use a strong model: in testing on a full game this pass fixed about 1,100 lines that every automatic check had passed, and small local models miss subtle meaning flips.
- Translate > 5. Find Suspect Lines: quick checks that point at lines that are probably wrong even though they pass every other check. They flag narration that lost its "I" (僕 in the Japanese, "he" in the English), a negative Japanese sentence with no not/never in the English, "he/him" with no man in the Japanese, a man saying "my pussy" (or a woman "my cock"), a glossary name missing from the English, the same Japanese translated differently elsewhere, romanised sound effects, leftover full-width punctuation or Japanese, and dialogue longer than the message box. The dialog shows a count and examples for each check; "Show in Table" lists just those lines. Nothing is changed. Measured on a reviewed game, about half of the flagged lines really needed a fix, against about 30% for a random line. The checks found 15% of what a full line-by-line review fixed, so they are a starting point, not a replacement for reading the translation.
- Sound effects: the built-in "Onomatopoeia / SFX" glossary has 28 more entries for common adult-scene sound effects (パンッ → Slap, ズチュッ → Squelch, ドピュッ → Spurt, ジュポッ → Slurp...). Models used to spell these out in romaji ("Pan!", "DOPPY", "Zuppuh"). Short ones that appear inside ordinary words (ズッ in ずっと, ビュッ in ビュッフェ) are left out. Post-processing also counts English lines that still look like romanised sound effects; they are listed for review and never changed automatically.
- The model now sees who said the earlier lines. RPG Maker MV/MZ context labels each previous line with its speaker ("[Yukiko]: ..."), as VX Ace already did, and a batch with several speakers lists who says each line ("Line1 = Yukiko; Line2 = narration; ..."). Whether a line means "you" or "he" usually depends on who spoke before. The labels follow speaker names when they are translated. Projects opened before this update keep their stored context until the game is opened as a new project.
- First-person narrator (Glossary > Speakers and Narrator): pick whose "I" the narration is, plus an optional second narrator for scenes told by someone else. Without it the model drifted into third person for the protagonist's own thoughts. Each scene is matched to its narrator by how that character says "I" in their dialogue (for example 僕 for one, 私 for the other); a line without a clue follows the narration before it. The narrator is suggested from the narration itself and only set when you choose it. Narration lines then carry a hint like "this is Mamoru's own first-person narration: refer to him as I/me". Saved in the project and in patches.
- Speaker genders (Glossary > Speakers and Narrator): set he/she for speakers that aren't actors, such as name-box speakers in VN-style games. Before, a gender hint only reached the model for characters in the game's actor list, so games whose cast exists only as speaker names got none, and the model guessed ("Is he not home?" about the heroine). The dialog lists every speaker by number of lines and shows sample lines (Japanese and English) for the one you select. It also suggests a gender with its reasons: first-person words (僕/俺/わし vs あたし), sentence endings (〜わよ/〜かしら vs 〜ぜ/〜ぞ), name endings (〜子, 〜郎) and words like Female/Male/母/父 in the name. Suggestions are only filled in when you click "Use Suggestions for Unknown", and never over a choice you made. Speakers with a costume or mood tag (`守人 私服`) now match their actor, and English or Japanese spellings of a name both work. Before the first batch, the app offers the dialog once if speakers with 10+ lines have no gender. Genders are saved in the project and in patches; older projects load as before.
- RPG Maker MV/MZ: after Export to Game, the app checks that every picture, sound, movie and picture-choice button the translated game names still exists. If a translation replaced a file name, the export result lists which names are missing and where, before a player ever sees "Failed to load". Dead references the original game already had (common in unused events) are compared against the untouched backup and not blamed on the export. The check only reads files.
- "Create Drop-in Patch" (Game menu, now the first patch option): a zip with the translated files already at the game's real paths (for example `www/data`), plus a README. Players back up the game's data folder, extract the zip over the game folder and say yes to replace. There are no install or uninstall scripts. The README names the game's real .exe. There is also a drop-in version of "Create Patch from Game Folder". "Create Install Package" is still there.
- Export to Game warns when YEP_MessageCore has "Word Wrap Space" set to false, which glues English words together across wrapped lines ("SHINRYU,I got"). It explains the fix (set Word Wrap Space to true in YEP_MessageCore's parameters) and offers to turn it on for you during the export; plugins.js is backed up first and is never changed without asking. Your answer is remembered for the project: Yes turns it on in every later export without asking again, No stops the question for that project. The translation wizard shows the same warning without changing anything.

### Fixed
- Translate Images found no text on most wide, short images such as choice buttons. Qwen 3.5 gives the text box across on a 0-999 scale but down in pixels, and the box was read as 0-999 both ways, shrank to a few pixels and was dropped (6 of 8 buttons in one game). Each direction is now read on its own. When the numbers fit either scale, the scale the model was asked for is kept unless it would lose the text or another reading clearly holds denser text, so busy pictures and CGs are read as before. Boxes with NaN or infinite numbers are skipped instead of stopping the image.
- RPG Maker MV/MZ: a translated string inside a Script command can no longer break the game's JavaScript. The string's own quote mark ("Don't" inside '...'), line breaks, a backslash at the end and a stray \x or \u are escaped, codes like \\C[2] stay as they are, and ${ in a `...` string can't run code. The translation now replaces the exact quoted string it came from: before, "勇者" could land inside a longer "勇者さま" earlier on the same line and break both.
- TyranoScript and KiriKiri: the full-width cleanup no longer turns ＊ ＠ ； ＃ at the start of a line into * @ ; #, which those engines read as a label, a tag, a comment or a speaker line. A full-width mark right after a backslash is also kept, so it can't become an RPG Maker code (\！ would have become the \! wait).
- Wolf RPG: dialogue quotes are restored again on message and choice lines (they had stopped when quote restoring was limited to message fields).
- Review with AI: fixes that would never be applied (to a line that isn't translated, or a name or other non-dialogue field) are now shown with the reason instead of being dropped silently, and fixes that add private-use characters, an ideographic space or a stray combining mark are refused. Accented letters are fine.
- Full-width punctuation left in English is converted: ！？。、：（）「」, full-width letters and digits, and full-width spaces become their normal forms ("Wait！！" becomes "Wait!!", "Yes、that" becomes "Yes, that"). ～ and ♡ are kept, and so are marks whose plain form is code in some engine (【】［］＜＞＼％｛｝), so the cleanup can never create a tag or a control code. Lines that still contain Japanese, such as picture-choice file names, are left alone, so a file name is never changed. Chinese, Japanese and Korean targets are not touched. This runs on new translations and in post-processing (about 140 lines in one game). Reviewed lines are never changed.
- Prompt text the model copies into its answer, such as a "Content type: dialogue line" line, is removed. A fresh answer made of nothing else is retried; an already-saved line made of nothing else is left alone rather than re-queued again and again.
- Dialogue quotes are kept. A Japanese line that is one 「...」 quote now comes out as "..." in English even when the model drops the quotes (Sugoi 14B dropped them on all but 26 of 4,418 lines in one game). Only message lines (dialogue, scroll text, choices) that are exactly one 「」 pair are changed, never names, database text or script strings; and replies that already have quote marks (including « » and „ “) are left alone. Running post-processing (or the wizard's cleanup) puts the quotes back in projects that are already translated; reviewed lines are never touched. TyranoScript, KiriKiri, CROWD and Ren'Py games still get no quotes, since they show dialogue in speech boxes.
- RPG Maker MV/MZ: the "Game font" export setting no longer wipes the rest of gamefont.css, and it uses the game's own font file when the game ships the font you picked. The swap used to replace the whole file with `local("<font>")`, which only finds fonts installed in Windows: a game that ships `fonts/mplus-1m-regular.ttf` showed Courier New for "M+ 1m", and other rules in the file (some games hide the video play button there) were lost. Now only the GameFont `@font-face` block is replaced, every other rule is kept, and a matching font file in the game's fonts folder is used first. Patch and install zips get the same CSS.
- RPG Maker MV/MZ: choices that are really button-image file names are no longer machine-translated. Picture-choice plugins such as kz_PictureChoices read a choice like `C_はい|350|200` as "show the image img/choices/C_はい at 350, 200", so a translated `C_Yes|350|200` made the game stop at the first choice with "Failed to load: img/choices/C_Yes.png". A choice whose text (or the part before the first `|`) is exactly the name of an image in the game's img folder is now listed as Skipped with a note. Projects that already machine-translated one keep the original name on export (the log says which). If you redraw the button under a new name, set the choice to Reviewed and your text is written.
- Install packages and patches made from a game folder turned the translation splash on but left out the splash's files, so a fresh install failed with "Failed to load: js/plugins/TranslationSplash.js". The zip now includes the splash plugin and its images (and the encrypted copy for games with encrypted images). With the splash turned off in Settings, the zip no longer enables it. Zips are also written to a temporary file first, so a failed export no longer replaces an earlier zip. install.bat now copies every file the package carries (it used to copy only data, plugins.js, word wrap and the font, so the splash files never reached the game), and uninstall.bat removes only the files install.bat added or puts back the ones it replaced. Patches made from a game folder now include the word wrap plugin when their plugins.js turns it on, and a UTF-8 BOM in System.json no longer hides an encrypted game's key. A patch zip carries your current YEP_MessageCore "Word Wrap Space" setting, and an unreadable plugins.js now stops the export with an error instead of being left out of the zip. The drop-in README lists exactly the files and folders to back up.
- RPG Maker MV/MZ games using YEP_MessageCore that put the speaker's name box at the end of a message (`「…」\n<name>`) now get it treated like a name box at the start: the speaker shows in the table and the AI context, the name is translated with the other speaker names and written back at the end on export (also on lines with nothing else to translate, like `「……」\n<name>`), and glossary checks no longer count the name as a term in the dialogue. Only the exact `\n<name>` code ending the message counts; tags like `<WordWrap>` or a code followed by more text are left in the text. Projects saved by earlier versions load and export exactly as before (their end-of-message names stay as they were), also when imported into a fresh parse; games opened fresh get the new handling.

## [1.2.2] - 2026-11-20

### Fixed
- RPG Maker MV games exported with the translation splash crashed ("undefined is not a function") when the splash ended. The splash called a function only RPG Maker MZ has. To fix a game you already exported, export it again with this version and the splash still on. That replaces the broken plugin file.

## [1.2.1] - 2026-11-09

### Fixed
- Local translation with Ollama is much faster on Windows, about 60% more lines per minute (measured with Sugoi 14B: 57 to 94 lines a minute; a 20,000-line game takes roughly 4 hours instead of 6). Every request to `http://localhost:11434` first waited about 2 seconds while Windows tried the IPv6 address, which Ollama doesn't listen on. The app now connects to `127.0.0.1` for a `localhost` address. Your saved Ollama URL and what the settings show are unchanged. A Custom server on your own PC (for example llama.cpp) gets the same fix. If a proxy setting would catch `127.0.0.1` (for example a proxy that only skips `localhost`), or the address is `https`, the app keeps using the address exactly as typed, so those setups work as before.
- Ollama no longer reloads the model when the first full batch arrives: the context size now starts at 8K, the size every normal batch fits in, and only grows when a request needs more. The model preload uses the same size.

## [1.2.0] - 2026-11-09

### Added
- Wolf RPG: games made with WOLF RPG Editor 3.x can now be translated (experimental). Their text is stored as UTF-8, and the app now reads and writes it that way, deciding for each file from its own header. Packed 3.x games (`Data.wolf`) are unpacked like 2.x ones. Two kinds of 3.x games are still turned away with a plain message that names the file and the reason, and your game files are not changed: games made with WOLF RPG Editor 3.5 (their data is compressed), and games whose data or archive is protected with WOLF RPG Editor Pro (the app does not remove that protection). If any text in a game can't be read in its file's encoding, the game is also turned away instead of showing garbled lines. Thanks to [WolfTL](https://github.com/Sinflower/WolfTL) by Sinflower (MIT License) for the 3.x format details.

### Changed
- Wolf RPG: a translated line with characters a 2.x game can't store (for example an accented letter or a long dash) is still written with "?" in their place, but the export now lists those lines so you can fix them. Data files encrypted with WOLF RPG Editor's protection are no longer opened: the old code read them in the wrong encoding and wrote them back in a form the game can't read.

### Fixed
- Wolf RPG: games whose data is packed in `Data.wolf` can be opened again in the Windows release. Before, every such game failed with an "ImportError: Wolf_RPG_Decompyler not found" message. The app now unpacks `Data.wolf` with [UberWolf](https://github.com/Sinflower/UberWolf) (MIT License), which ships inside the app. It unpacks into a temporary folder first and only then moves the files into `Data/`. `Data.wolf` itself is never changed, and files already in a `Data/` folder are never replaced or deleted. If unpacking fails, the game folder is left as it was and a plain message explains why (you can then unpack the game yourself with UberWolf and open the folder again). Archives made with WOLF RPG Editor 3.5 or protected with WOLF RPG Editor Pro are recognised from the archive header and turned away with a plain message without being unpacked.
- Wolf RPG: an unpack that only got part way (for example because the drive filled up) is no longer used. Before, the app could accept a `Data/` folder with the text files but without all the pictures and sounds, and the export then moved `Data.wolf` aside so the game ran from the incomplete folder. The app now checks for enough free space before it starts (about twice the size of `Data.wolf`), and afterwards checks that everything came out. If not, nothing is kept and `Data.wolf` is not touched.
- Wolf RPG: the window no longer freezes ("Not Responding") while `Data.wolf` is unpacked, which can take minutes for a big game. If an unpack was cut off anyway (the app was closed or crashed), its temporary folder in the game folder is removed the next time you open the game, and a `Data/` folder it was only part way through filling is completed then.
- Wolf RPG: a game update installed after you exported a translation is no longer undone. The update brings a new `Data.wolf`, but the app kept reading the old `Data/` folder, and the next export moved the new `Data.wolf` aside. The app now notices this and stops with a message explaining which files to move out of the game folder so the updated game can be opened.
- Wolf RPG: Restore Originals no longer unpacks `Data.wolf` when nothing was exported yet. It now just says there is nothing to restore.
- Wolf RPG: when a game is turned away after its files were unpacked into a `Data/` folder that was already there, the message now says so, instead of saying your game files were not changed.

## [1.1.3] - 2026-11-08

### Fixed
- RPG Maker MV/MZ: plugin note tags whose value is an image file name are no longer machine-translated. Some plugins build pictures from these names (for example `<baseName:...>` loading `name1.png`, `name2.png` ... for enemy animations), so exporting English there broke the images. Such tags now appear as Skipped with a note. Projects that already machine-translated one keep the original name on export (the log says which). If a tag really is on-screen text that happens to share an image's name, translate it by hand and set it to Reviewed.

## [1.1.2] - 2026-11-07

### Added
- OpenRouter is now a named provider (one key, many models, with a built-in address). Unlike "Custom", it never shares or overwrites your Ollama address.

### Changed
- Model suggestions now depend on the target language set in Settings. For English, the Suggest Model dialog picks Qwen3.5 9B (8 GB), Sugoi 14B i1-IQ4_XS (12 GB) or Sugoi 14B Q4_K_M (16 GB+). For any other language it picks Qwen3.5 9B (8 and 12 GB) or Qwen3.5 9B Q8 (16 GB+), because Sugoi is English only. Sugoi models are hidden from the main list and greyed out as "English only" in the specialist list when the target is not English. New list entries: Sugoi 14B i1-IQ4_XS and i1-IQ3_M (for 10 GB cards) and an unofficial Qwen3.8 27B build. Qwen3.5 4B and Qwen3.5 MT 2B are now marked as not recommended.
- New translation prompt (prompt v2), shared by every engine, local and online models, and
  single-line and batch requests. Its approach is adapted from
  [DazedMTL](https://github.com/dazedanon/DazedMTLTool)'s system prompt (MIT License). It frames
  the job plainly as translating an adult game, without the old "never refuse / licensed project"
  wording. It checks who does what to whom: narration in the first person stays "I" for the
  whole scene (the narrator's gender comes from the character info, never assumed), body parts
  and actions stay with their owner, "lets me" / "for you" forms keep their direction, and "if"
  or "I felt that" sentences stay hypothetical. The old "if the gender is unclear, use they"
  rule is gone; pronouns now follow the previous lines and the character info. It keeps names,
  speaker labels and item/skill/enemy names capitalised, keeps laughs and sound words as sounds
  (Fufu, slapping sounds) instead of puns, writes drawn-out words with ～ and `＝` names as
  "Bunker (Bet)", keeps blank lines, and uses "..." for ellipses. Batch requests include a few
  short examples. If you never edited the prompt, your saved copy of the old default is replaced
  with the new one when the app starts. An edited prompt is kept as it is.
- The grammar polish prompt now also keeps who does what, a first-person narrator, and the
  capitals on names.

### Fixed
- A reply that writes the hero's current name (or a value) in place of a name or variable code
  such as `\n[1]`, `\N[1]` or `\V[3]` is no longer saved: the line is retried, and rejected if
  the code is still missing. Before, a renamed hero could keep the old name in that line.
- Names from your project glossary are sent to the model with their capitals ("Migaro", not
  "migaro"). A glossary name the model wrote in lowercase is corrected, and so is a speaker
  label on a dialogue's first line or in the name box.
- In a batch, an answer that belongs to a different line is retried on its own instead of being
  saved. This covers the same answer given for two different lines, and a long line answered
  with one or two words.
- A line that starts with a blank line keeps it. A Japanese "……" left in an English reply
  becomes "...", and a stray carriage return becomes a normal line break.
- A ruby code (`\r[word,reading]`) in the surrounding context or the translation history is
  shown to the model as the word itself, so the model no longer copies the code or breaks the
  line at it. Other codes in the history were already shown as markers.
- Each line in a batch now gets the speaker hint for its own speaker. Before, the whole batch
  used the hint of its first line.
- Restarting or closing Ollama from the app no longer leaves its model runners (`llama-server.exe`)
  running in the background. These leftovers could hold many GB of RAM and nearly all VRAM. The
  app now ends Ollama together with its runners and cleans up runners left behind by earlier
  restarts. It only ends runners from Ollama's own install folder whose Ollama has already
  exited, so a separate llama.cpp, or an Ollama that is still running, is never touched. If the
  Ollama the app started already uses the requested worker count, it is no longer restarted.
- A control-code marker that a small model rewrote (for example `"CODE1"`, `CODE1` or `{CODE1}`)
  is no longer written into the game as text. When it's clear which code was meant, the code is
  put back. Otherwise the line is retried on its own or left untranslated.
- Local runs no longer reload the model before every batch. The context size sent to Ollama is
  rounded up to a few fixed sizes and doesn't shrink during a session, so the loaded model is
  reused instead of being restarted for each slightly different batch. The size that sticks
  stops at 8K: an unusually large batch gets a bigger size for that one request, but later
  batches go back to 8K, so one big batch no longer keeps the model at 12-16K (several GB more
  VRAM, which could spill an 8-12 GB card) for the rest of the session.
- An online model that doesn't exist or that your account can't use now stops the run once with a
  clear message instead of failing every line. This includes OpenRouter's "No endpoints found
  matching your data policy" (common with :free models), which now points you to
  openrouter.ai/settings/privacy.
- A reply that was cut off at the length limit, or that the content filter cut partway, is no
  longer saved as a translation. The batch falls back to single lines and a failed line is reported.
- OpenRouter model names with a mistyped variant (`:fre`, `:Free`, `:FREE`) now stop before
  sending anything. Before, OpenRouter could quietly serve the paid model instead.
- Blocked lines now say why the content filter blocked them when the provider gives a reason
  (for example "Blocked by Google Gemini's content filter: PROHIBITED_CONTENT"), or "reason not
  given".
- Stop now stops within about a second, even while an online model is slow to answer. Lines
  that were in flight stay untranslated (not marked as errors), and opening, loading or closing
  a project no longer asks you to stop the run again after you already pressed Stop. Online
  requests now give up after 5 minutes instead of up to 17.
- A free tier's daily limit (OpenRouter free models, Gemini free tier) now stops the run once with
  "Daily free limit reached … try again tomorrow" instead of backing off and retrying for hours.
  A bad key, no credit or a paid-model swap found during a retry now also stops the run.
- Running out of credit on OpenAI ("You exceeded your current quota") or Anthropic ("Your
  credit balance is too low") now stops the run once with a "no credit left" message. Before,
  OpenAI's message was treated as a rate limit and retried for hours, and Anthropic's failed
  every line. Ordinary rate limits still wait and retry.
- Grammar polish now goes through the same checks as translation. A polished line that replaces
  a name or variable code (such as `\N[1]`) with a name, or leaves a `«CODE»` marker in the
  text, is not saved: the line keeps its current translation and is reported.
- The run-paused message now names the real cause. Online providers are no longer told to restart
  Ollama.
- Each online provider now keeps its own API key. Saving an OpenRouter key no longer erases your
  saved Gemini key: switch back and the Gemini key is shown and used again. A key is only ever
  sent to the provider it was saved for, Save stores the box only under the provider shown, and
  clearing the box removes only that provider's key. Settings from older versions are kept: a
  saved key goes under the provider it was saved for, and a key from an old file saved on Ollama
  (whose provider can't be known) stays in the file but isn't used.
- Downloading a model with `ollama pull` no longer fails when Ollama prints its spinner characters.
- The model box in Settings now shows its dropdown arrow; the Refresh button no longer covers it.
- Model suggestions are no longer stuck on old models: the list updates from GitHub, shows which models you've installed, and lets you pull any Ollama tag.
- Qwen 3.5 and other strict local models no longer reject batches with "System message must be at the beginning".
- Lines blocked by an online model's content filter are now marked as blocked instead of crashing the batch.
- A missing model or a bad API key now stops the run once with a clear message instead of retrying every line.
- Online AI models now keep their own batch size and worker count per engine, so switching to Gemini (or any cloud model) no longer uses your local 5-line batches. Your existing local values are unchanged; Settings shows which set the Engines tab is editing.
- Running from source on Linux or macOS no longer crashes when unloading models, starting
  Ollama or using Open in RPG Maker. These systems still aren't officially supported. Install
  Ollama for your system, start it yourself (`ollama serve`) and pull your model
  (`ollama pull qwen3.5:9b`) before you run `python main.py`. Open in RPG Maker and the
  EasyRPG Player download only work on Windows.
- Cloud providers: Settings no longer suggests models that have been shut down or are about to
  be (Gemini 2.0/2.5, GPT-4.1, GPT-5, deepseek-chat, Claude Sonnet 4.5). With an API key entered,
  the model list now comes from the provider itself, with up-to-date suggestions as the fallback,
  and your saved model stays selected even if it isn't listed. Newer OpenAI and Claude models are
  no longer sent a temperature setting they reject, and Claude is no longer sent a JSON mode it
  rejects. A model with no known price shows its cost as "unknown" instead of $0. Gemini 3.x
  models now think less, so short replies such as names are no longer cut off. Only Gemini was
  tested with a live key; if OpenAI, Claude or DeepSeek gives errors or empty or cut-off lines,
  please open an issue.
- A game file the translator wrote that a game update (or you) later deleted is no longer brought
  back from the backup on the next export. The export leaves it out and lists it as changed
  outside the translator.
- The English patch's uninstall.bat now also removes added data files whose names have spaces,
  Japanese or symbols such as `&`, `%` or `!`. A name that could point outside the data folder is
  never deleted; uninstall.bat lists it instead.

## [1.1.1] - 2026-11-03

**VX Ace users: please update.** Earlier versions (1.0.0–1.1.0) could save broken data into exported
VX Ace games, which can cause crashes or wrong text. If you exported a VX Ace game with an older
version, run Restore Originals, then export again with 1.1.1.

A safety release. Code reviews and tests on copies of real games found ways the app could damage
game folders, put translations in the wrong place or lose your review work. This release fixes the
problems listed below.

### Fixed

Game files and backups:

- **RPG Maker VX Ace: exporting no longer scrambles the game data.** The `.rvdata2` writer numbered
  objects differently from Ruby, so after any translated line the game's internal links pointed at
  the wrong objects (event commands turned into move routes or numbers). On a real game this hit
  most maps. Exports, the script plugins and the window scaler now write files the way Ruby does,
  and text the app can't decode is written back byte for byte.
- **Wolf RPG: Restore Originals could delete your save files.** For games that keep `BasicData/`
  and `MapData/` in the main folder, backup and restore now only touch those two folders, never
  the whole game folder.
- **No more half-written game files.** Every engine writes game files, backups and the VX Ace
  script patches safely. A crash, a full disk or a locked file leaves the old file in place
  instead of a broken one, and an interrupted first backup is never treated as complete.
- **Restore Originals is safe to interrupt.** A failed restore leaves the game as it was. If the
  app or PC stops in the middle of the final swap, the game folder is put back the next time the
  game is opened, exported or restored (RPG Maker MV/MZ, VX Ace, Kirikiri, TyranoScript; Wolf RPG
  on the next restore; for RPG Maker MV/MZ also when a saved project is resumed), and you are told.
  Leftover copies are kept aside, never deleted.
- **Restore Originals keeps files a game update added** instead of deleting them. If only the
  final clean-up fails (a file in use), the restore is reported as done, with a note saying where
  the leftover copy is, instead of "Restore Failed".
- **Files changed outside the translator are never overwritten, and the backup is never
  replaced.** Each export now remembers exactly what it wrote. If a game file later matches
  neither that nor the backup -- a game update, RPG Maker re-saving it, a hand edit -- the next
  export leaves that file alone, does not touch the backup, and reports it as "changed outside
  the translator" in "Export Incomplete". It used to copy the old backup over a game update. If
  the game was updated, start a new project on a clean copy of the updated game; if you edited
  it in RPG Maker, run Restore Originals first or re-export from a clean copy. A data file the
  backup has no copy of is only written when the app can prove it never wrote it before.
  `plugins.js` and `gamefont.css` are covered too, and the steps after an export (plugin patches,
  font and scaler changes) leave flagged files alone. The record is written before the export
  starts, so a crash never turns the check off; if it can't be saved at the end, the export says
  so, and TyranoScript system files stay journaled until it is saved.
  **Projects exported with 1.1.0** have no such record yet: their first export with this version
  works as in 1.1.0 (files are rewritten from the backup), and from then on changes are caught.

Translations in the right place:

- **RPG Maker MV/MZ: translations land on the right line.** Dialogue, scrolling text, comments
  and choices are written to the exact event and position they came from. Before, a line that
  appears in several events could get its translation in the wrong event and stay Japanese in
  the one you translated.
- **RPG Maker MV/MZ: messages kept in one Show Text command are exported.** Games translated or
  edited by other tools often keep a whole message, line breaks included, in one command. Those
  translations were silently skipped.
- **A translation is never written over text that changed.** Every engine that places translations
  by position (RPG Maker MV/MZ, VX Ace, 2000/2003, Wolf RPG, Ren'Py, Kirikiri, TyranoScript, CSV
  games, Crowd) now checks that the original is still there. After a game update or a hand edit,
  the game's new text is kept. Before, the old translation replaced the new line.
- **SRPG Studio:** two identical lines with different translations each keep their own
  translation (both used to get the last one).
- **Reverted lines no longer stay in English** in VX Ace, 2000/2003, Wolf RPG and Crowd games.

Honest reports:

- **"Export Complete" only when it really is**, for every engine. You now see "Export Incomplete"
  with the files and line counts when a file could not be written, or when translated lines
  could not be placed because the game's text changed or the line is gone. The advice matches
  the cause. The install package (patch zip) and the Translation Wizard report the same way; the
  wizard keeps an incomplete export or package on screen at the end instead of "complete".
- **This version does not merge a game update into an existing project.** To translate a new
  version of a game, start a new project on a clean copy of it (Import Translations can bring over
  your existing work). Resuming a project never changes or removes your existing lines and never
  writes to the backup. For RPG Maker MV/MZ, resuming still adds plugin and `System.json` entries
  the project doesn't have yet (as before), and puts back a folder an interrupted Restore
  Originals left out.
- **Files that can't be read are listed** when you open a project, instead of their text silently
  missing.

Install package (RPG Maker MV/MZ patch zip):

- **The package contains every data file**, including files only the current game has. They
  used to be left out without a word. A file changed outside the translator is left out and
  reported (the player's own copy is kept).
- **`install.bat` never removes a game file.** It copies `data/` to `data_original/` and copies
  the translated files over `data/`; files the package doesn't have stay in the game. Before, it
  renamed or deleted `data/`, so the player's game could lose a map and crash. If copying fails
  half-way, the previous files are put back and the package is kept. Running `install.bat` again
  finds the `data_original/` from the first try and asks you to type YES to keep it; this is
  expected after a failed install. Read-only game files no longer stop it. A `data_original/` left
  by an earlier install is never reused without asking (uninstall would put those older files
  back), and the message tells you not to delete it yourself.
- **`uninstall.bat`** removes the data files the package added, copies the originals back, and
  deletes `data_original/` only when that worked. Files a later game update added are kept.

Your work is kept:

- **Ren'Py projects from earlier versions keep their work** after the dialogue numbering changed
  in this version (see below): saved projects are re-matched by text when they are opened.
- **Your reviewed lines are left alone.** Automatic clean-up, code repair and bulk grammar polish
  no longer change, clear or re-translate lines you marked Reviewed, and polish no longer turns
  Reviewed lines back into Translated. If you edit a line while the AI is still working on it,
  your edit wins.

Engines:

- **Wolf RPG Editor 3.x games are recognised (including `GamePro.exe`) and refused** with a clear
  message instead of being opened with garbled text and exported into broken files.
- **Ren'Py:** scripts in subfolders of `game/` are translated, and lines ending in `with …`,
  `nointeract` or `id …` are no longer skipped. `[player]`-style variables are protected from the
  AI, and stray `[` or `{` are escaped. A backslash or quote in a translation can no longer break
  the script line, and a character name containing `\"` is no longer cut short. Translations with
  a leftover `«CODE»` placeholder are rejected instead of written into the game.
- **RPG Maker MZ:** plugin settings that are fixed choices (`@type select`) or font names are no
  longer offered for translation or written back, including in existing projects. Translating them
  broke the plugin.
- **Wolf RPG:** file paths with spaces or brackets are no longer offered for translation, and
  export no longer fails when a `Data.wolf.bak` already exists.
- **Translator notes:** a scene-break line (`---`, `***`, `━━━`, `＊＊＊`…) no longer cuts off the
  rest of a translation.
- **Crowd:** curly quotes from the AI no longer turn into `"` characters that can break scripts.
- **CSV games:** a column of numbers or sound IDs next to the text is no longer mistaken for the
  English column and overwritten. The file is skipped and the export says so.
- **SRPG Studio:** numbers in the game data are no longer offered as text to translate.
- **Kirikiri:** bytes the app can't decode are kept as they are instead of becoming `?`.

### Changed

- Bulk grammar polish only polishes lines that aren't marked Reviewed.
- RPG Maker 2000/2003 export asks before adding EasyRPG Player to the game folder.
- Writing translations to the game no longer freezes the window on large games.
- Ren'Py: lines ending in `with …`, `nointeract` or `id …` are now dialogue, so later lines of the
  same label are numbered differently. Saved projects are re-matched by text automatically.

### Security

- The app no longer force-kills every Ollama on your PC without asking. It only restarts the
  Ollama it started itself; restarting someone else's needs your OK. A remote Ollama that is down
  is reported instead of restarting a local one.
- EasyRPG Player is downloaded only with your consent, and checked against a pinned SHA-256 hash
  before it is used (the cached copy is re-checked too).
- "Open in RPG Maker" now warns that saving in the RPG Maker editor rewrites the game's data
  files, and that the next export will then report them as changed outside the translator and
  write none of them until you run Restore Originals (only if the game was not updated
  meanwhile; after an update, reinstall or re-copy the game instead).
- "Open in RPG Maker" no longer runs a shell command, so folder names containing `&` can't run
  other commands.
- SECURITY.md now describes what is actually sent to cloud providers, that API keys are stored in
  plain text in `_settings.json` next to the app, and what the app downloads.

## [1.1.0] - 2026-11-01

A visual overhaul. Nothing about how translation works has changed; the app just looks and reads
like a modern tool now, with a palette taken from the logo ("candlelit study": ink navy, parchment
and candle amber) in both dark and light themes.

### Changed

- New look throughout: Lucide icons on menus, tabs and the file tree; flat tabs; no more boxed
  group frames; readable type and contrast (WCAG AA for text).
- One workflow bar: the old toolbar and pipeline strip are merged into a single stepper with a
  clear "Next" button. "Apply to Game" becomes the main button once export is the only step left.
- Main screen: the table now takes the full height, with the editor in a collapsible side pane.
  Ctrl+Enter in the English box saves and jumps to the next untranslated line.
- Rows show their status as a coloured stripe plus a shape (ring, dot, tick) instead of full-row
  colour fills, so they are calmer and readable for colour-blind users. English is shown larger
  than Japanese, File and Event are merged into one compact "Where" column, and dialogue lines
  show the speaker as a coloured name tag.
- One search box with filter pills replaces the row of dropdowns and checkboxes.
- New project header: game title, engine and translated / reviewed progress.
- Welcome page: logo, drop-a-folder area, step cards, engine badges and recent projects.
- Event Viewer and Translation Queue use the same side-editor layout and icons; empty tabs now
  explain themselves instead of showing a blank pane.
- Settings → Options is grouped into sections, each option with a one-line explanation.
- The GPU panel shows VRAM and GPU use as slim bars with the reading beside them.

### Fixed

- Large projects scroll and filter more smoothly (speaker names and display text are cached).

## [1.0.1] - 2026-10-30

A small maintenance release: a better default model for new installs, the new licence, and updated
dependencies.

### Changed

- Licence: now PolyForm Noncommercial 1.0.0 (free for any non-commercial use; no commercial use).
  v1.0.0 and earlier stay under the Business Source License 1.1. Added THIRD_PARTY_NOTICES.md with
  DazedMTLTool's MIT licence.

### Fixed

- A fresh install now defaults to the recommended model, Qwen 3.5 9B. It used to default to Qwen3 14B,
  which the model picker itself marks as too large for 12 GB cards.

### Updated

- Dependencies refreshed (openai, pydantic, certifi, PyQt6-sip, pyspellchecker and others) and
  CI actions updated.
- The README lists Wolf RPG Editor and CSV Game (both experimental) and has fresh screenshots.

## [1.0.0] - 2026-10-04

First numbered release. Earlier builds were run from source only; from this
version on, a ready-to-run Windows download is attached to each GitHub Release.

### Why this version — please upgrade

Every part of the app (translation engine, all game-format parsers, export,
interface and image translation) was reviewed line by line and roughly 200
bugs were fixed. A test suite of 400+ automated tests now runs a fake game
through the full translate → export pipeline on every change, so these bugs
can't quietly come back.

Several bugs in the old version could **lose your work or damage game files**.
If you used an earlier version, these are the ones that matter most:

- **Lost progress:** opening a second game could auto-save it *over the first
  game's save file*, wiping its translations.
- **Translations in the wrong game:** switching or closing a project while a
  batch was running could write the old game's translations into the new one.
- **Edits landing on the wrong line:** after filtering the table or switching
  events in the Event Viewer, typing could change a *different* entry than the
  one shown in the editor.
- **Crashes mid-batch:** the app could crash outright (losing anything since
  the last auto-save) when the glossary updated during a batch, or get stuck
  showing "translating" forever after an error.
- **Good English being "fixed" into bad English:** the clean-up step split
  correct words ("Understand" → "Under stand", "Nevertheless" → "Never the
  less") and erased valid translations of lines quoted with `"…"`.
- **Games that wouldn't start after Restore Originals** (MV/MZ with word wrap
  injected), and an `uninstall.bat` in exported patches that never restored
  anything.
- **Corrupted game files:** Wolf RPG database export was off by one byte per
  string and crashed partway; RPG Maker 2000/2003 treated its own backups as
  maps; Ren'Py, VX Ace, RPG Maker 2000/2003 and CSV exports could put
  translations on the wrong lines or drop the last line.
- **Image translation** placed text in the wrong spot on most images, could
  erase opaque title screens entirely, and overwrote original images without
  a backup when exporting more than one folder.
- **Security:** a malicious Kirikiri `.xp3` archive could write files outside
  the game folder when extracted.

The pre-overhaul code is preserved as the `legacy/v2` branch and the
`v2-pre-overhaul` tag if you ever need it, but it is no longer maintained.

### Upgrading from an older version
- Your saved projects (`_translation_state.json` / auto-saves) and
  `_settings.json` keep working — open them as usual. RPG Maker MV/MZ and
  Ren'Py projects are upgraded automatically the first time you load them
  (a backup of the old save is kept as `<name>.pre-v2.json`, and a message
  tells you how many entries were carried over).
- Lines that start with a character-name code (e.g. `\N[1]は剣を手に入れた！`)
  used to lose the name. They are now kept as one line; the upgrade message
  tells you how many to retranslate.
- Re-export ("Apply Translation to Game") once after upgrading so your game
  files get the corrected export.

### Added
- Welcome screen and Project › Open Recent for your last 10 games.
- Translate › Undo Last Bulk Change (Ctrl+Shift+Z) for Replace All, Apply
  Glossary, Word Wrap, Clean Up, Consistency Pass, Reset All and Mark Event
  Reviewed.
- A working light theme, clearer error messages, confirmation before
  destructive actions, and remembered window layout.
- Qwen 3.5 9B is now the recommended model in the model picker; Sugoi Ultra
  is listed as the alternative Japanese → English specialist.
- "Import from Game Folder" (pulling text from an English release of the same
  game) now matches lines reliably even when the English version adds or
  renames things.
- Help → About with the version number.
- Windows download: a portable `RPGMakerTranslator-<version>-win64.zip` on the
  Releases page. Extract it and run `RPGMakerTranslator.exe`, no Python install needed.
- Version number shown in the app and in the exe's Windows file properties.
- Unexpected errors are now caught: the project is auto-saved, a message box
  explains what happened, and the details are written to `_error.log`
  instead of the app closing without warning.

### Fixed
- **Translation quality and safety**
  - Leftover `«CODE»` placeholders and mangled variants (`<<CODE1>>`, `[CODE1]`,
    `« CODE 1 »`) are repaired or retried instead of leaking into the game.
  - Batch translation retries entries with leftover Japanese or malformed
    output one by one, and leaves them untranslated rather than writing bad text
    (for example `['a', 'b']`) into the game.
  - Ollama context size now fits the prompt, so long system prompts and large
    batches are no longer silently cut off.
  - Unfinished `<think>` reasoning blocks and trailing "Note:" commentary from
    the model are removed more reliably, while real dialogue that starts with
    "Note:" or contains separator lines is kept.
  - Quotes around a whole line are stripped only when the model added them, and
    correct pronoun hints are used when speaker names are already in English.
  - Stop/Cancel now also interrupts retries, variant generation and rate-limit waits.
  - Cloud providers: newer OpenAI models (gpt-5 / o-series) get the correct
    request parameters, and timeouts are reported clearly.
- **Export and game files**
  - Re-exporting after reverting entries restores the original text instead of
    leaving English from an earlier export.
  - Ren'Py, Kirikiri, TyranoScript, CSV and other text engines keep each file's
    original encoding, BOM and line endings, and multi-line entries are written
    back to the correct lines.
  - Kirikiri UTF-16 scripts and TyranoScript/Kirikiri engine detection fixed.
  - RPG Maker 2000/2003: dialogue longer than the original message box now
    flows into additional boxes instead of being cut off.
  - Crowd engine: characters the game's encoding can't display are replaced
    instead of breaking the export.
  - CSV games: the English column is only written when it is clearly empty, so
    real game data is never overwritten.
  - The translation splash screen works in encrypted MV/MZ games and in
    deployed `www/` folder layouts.
- **Image translation**: more reliable text detection on small images, no
  more rendering of untranslated or empty text, and the verify check no longer
  reports a pass when it could not check.
- **Post-processing**: fewer false "fixes" (word splitting no longer touches
  plugin commands or note tags in RPG Maker games; common phrases such as
  "every one of" are left alone).
- **Interface**: many stability fixes in the main window, translation table,
  event viewer, queue panel, settings, wizard and GPU monitor; background tasks
  no longer freeze or crash the window when they finish.
- A corrupt `_settings.json` is backed up to `_settings.json.bak` and the app
  starts with defaults instead of failing.
