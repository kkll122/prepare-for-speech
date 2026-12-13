# Third-Party Notices

`prepare-for-speech` bundles or integrates the following open-source datasets / resources.

---

## 1. ECDICT (`lexicons/ecdict_core.tsv.gz`)

- **Upstream project**: [skywind3000/ECDICT](https://github.com/skywind3000/ECDICT)
- **Usage**: Compact offline English-to-Chinese reference dictionary subset (~149.7k headwords + ~12.1k morphological lemma links, compiled via `scripts/build_offline_dict.py`) used for zero-token local click-to-lookup inside Prepare for Speech.
- **Swapping / Replacement**: Users who prefer a full 770k database or an alternative license (e.g., CC BY-SA 4.0 Wiktionary / Kaikki) can drop a custom `offline_dict.tsv.gz` or `ecdict.csv` into their local data directory's `lexicons/` folder (`%LOCALAPPDATA%\prepare-for-speech\lexicons\` on Windows, `~/Library/Application Support/prepare-for-speech/lexicons/` on macOS, `~/.local/share/prepare-for-speech/lexicons/` on Linux); user files automatically take priority over the bundled core dictionary.
- **License**: MIT License

```text
MIT License

Copyright (c) 2025 Linwei

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
