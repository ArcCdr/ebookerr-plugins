# ebookerr plugins

22 plugins — generated from the released packages by `python -m ebookerr_sdk.pack index`; do not edit by hand.

| Plugin | Id | Kind | Version | Summary |
|---|---|---|---|---|
| Literotica search | `literotica_stories` | Catalog | 2.7.0 | Fetches stories with Literotica search |
| Literotica - My Home | `my_literotica` | Catalog | 1.6.0 | Lists new story publications from the authors you follow on Literotica (from "My Home" activity wall) |
| Patreon memberships | `patreon_stories` | Catalog | 2.8.0 | Scans every Patreon membership you hold — paid, cancelled or free — for posts you can open that carry a story file |
| URL Story Extractor | `url_story_extractor` | Catalog | 2.6.1 | Extracts the stories listed on any page — an author's works, a series, a favourites list — using FanFicFare's site adapters, falling back to generic link scraping. |
| Calibre library import | `calibre_import` | Source | 1.0.0 | Imports a Calibre library mounted read-only: details, ratings, custom columns, covers and what you have read. |
| DOCX download | `docx_download_source` | Source | 1.7.0 | Downloads a DOCX and converts it to EPUB in the library. |
| EPUB download | `epub_download_source` | Source | 1.6.0 | Downloads a story EPUB from a direct download URL. |
| FanFicFare | `fanficfare_source` | Source | 2.5.1 | Downloads stories from any site FanFicFare supports. |
| PDF download | `pdf_download_source` | Source | 1.7.2 | Downloads a PDF and converts it to EPUB in the library. |
| RTF download | `rtf_download_source` | Source | 1.7.0 | Downloads an RTF and converts it to EPUB in the library. |
| Text download | `text_download_source` | Source | 1.6.0 | Downloads a TXT/Markdown file and converts it to EPUB in the library. |
| Chapter Reorder | `epub_chapter_reorder` | EPUB | 2.6.0 | Puts an EPUB's chapters back into numbered order when the source delivered them shuffled. |
| EPUB Merge | `epub_merge` | EPUB | 2.8.0 | Combines several books into one, moving every chapter into the first book and deleting the others. |
| EPUB Normalize | `epub_normalize` | EPUB | 2.1.0 | Strip publisher styling that stops your reader applying its own fonts, colours, sizes, spacing and margins. |
| Audiobookshelf Sync | `audiobookshelf_sync` | Book | 1.0.0 | Publishes the audiobooks ebookerr prepares to your Audiobookshelf server and keeps your place in sync both ways, so its apps — on CarPlay and Android Auto too — resume where you stopped reading. |
| File metadata sync | `file_meta_sync` | Book | 2.5.0 | Syncs sidecar files (cover candidates, synopsis) with the library |
| Kavita Sync | `kavita_sync` | Book | 1.15.0 | Publishes your books to a Kavita server and reads your reading progress back. |
| Komga Sync | `komga_sync` | Book | 1.16.0 | Publishes your books to a Komga server and reads your reading progress back. |
| Cover generator | `llm_cover` | Book | 1.8.0 | Creates candidate covers for a book with image models you run or subscribe to: a language model first writes an image prompt from the opening chapters. |
| Synopsis generator | `llm_synopsis` | Book | 1.7.0 | Writes a book's synopsis from its opening chapters with a language model you run or subscribe to. |
| Narration (OpenAI-compatible) | `narration_openai` | Book | 1.1.0 | Finds a book's characters, who speaks each line and how, with a language model you run or subscribe to, so ebookerr can read it aloud with a voice per character. |
| Speech (OpenAI-compatible) | `speech_openai` | Book | 1.2.0 | Reads your books aloud with the voices of a speech server you run or subscribe to, such as a local Kokoro server or any server that speaks the OpenAI audio API. |
