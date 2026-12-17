import {
  App,
  PostMessageTransport,
  applyDocumentTheme,
  applyHostFonts,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

type AnyObj = Record<string, any>;

const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;

let mcpApp: App | null = null;
let transportMode: "mcp" | "http" = "http";
let state: AnyObj | null = null;
let curDeckId = "";
let curSlideIdx = 1;
let activeVocabTab: "unfamiliar" | "familiar" | "academic" | "domain" | "packs" = "unfamiliar";
let enViewMode: "tap" | "edit" = "tap";
let curSourceLang = "en";
let curTargetLang = "zh";
let curActiveRole: "source" | "target" = "source";
let enBlocks: string[] = [];
let curBlockIdx = 0;
let isNavigatingSlide = false;
let pdfLangManualOverride = false;
let unfamiliarWords: AnyObj[] = [];
let familiarSentences: AnyObj[] = [];
let lastStateRev = "";
let pollTimer: number | null = null;
let autosaveTimer: number | null = null;
let autosaveInFlight = false;
let dismissedPptxSha = "";
let pendingPptxUpdate: AnyObj | null = null;
const AUTOSAVE_INTERVAL_MS = 5 * 60 * 1000;
let saveTimer: number | null = null;
let saveInFlight = false;
let importInFlight = false;
let wordClickTimer: number | null = null;
let blockClickTimer: number | null = null;
let wordActionInFlight = false;
let quickWordActiveKey = "";
let currentAudioUrl: string | null = null;
let playbackRate = 1.0;

function setStatus(msg: string, cls: "" | "ok" | "warn" | "err" = "") {
  const el = $("statusLine");
  el.textContent = msg;
  el.className = "status-line" + (cls ? " " + cls : "");
}

function escHtml(s: string): string {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

async function callTool(tool: string, args: AnyObj = {}): Promise<AnyObj> {
  if (transportMode === "mcp" && mcpApp) {
    const res = await mcpApp.callServerTool({ name: tool, arguments: args });
    if (res?.isError) {
      const errTxt = (res.structuredContent as AnyObj)?.error || (res.content?.[0] as AnyObj)?.text || "Tool failed";
      throw new Error(String(errTxt));
    }
    if (res?.structuredContent) return res.structuredContent as AnyObj;
    const raw = (res?.content?.[0] as AnyObj)?.text;
    return raw ? JSON.parse(raw) : { ok: true };
  }
  const resp = await fetch("/api/call", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tool, args }),
  });
  const data = await resp.json();
  if (!resp.ok || data?.ok === false) {
    throw new Error(data?.error || data?.detail || `HTTP ${resp.status}`);
  }
  return data;
}

function countEnWords(txt: string): number {
  const m = (txt || "").match(/[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*/g);
  return m ? m.length : 0;
}

function playBase64Audio(b64: string, mime: string, autoPlay = true) {
  const safeMime = mime || "audio/mpeg";
  const audio = $<HTMLAudioElement>("ttsAudio");
  const tryPlay = () => {
    audio.playbackRate = playbackRate;
    audio.loop = $<HTMLInputElement>("chkLoop").checked;
    audio.load();
    if (autoPlay) audio.play().catch(() => {});
  };
  try {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const blob = new Blob([bytes], { type: safeMime });
    if (currentAudioUrl) URL.revokeObjectURL(currentAudioUrl);
    currentAudioUrl = URL.createObjectURL(blob);
    audio.onerror = () => {
      audio.onerror = null;
      audio.src = `data:${safeMime};base64,${b64}`;
      tryPlay();
    };
    audio.src = currentAudioUrl;
    tryPlay();
  } catch {
    audio.src = `data:${safeMime};base64,${b64}`;
    tryPlay();
  }
}

function formatTimeSec(sec: number): string {
  const s = Math.max(0, Math.floor(Number.isFinite(sec) ? sec : 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

function seekAudio(deltaSec: number) {
  const audio = $<HTMLAudioElement>("ttsAudio");
  if (!audio || !audio.src) {
    setStatus("请先点「🔊 合成跟读本页」", "warn");
    return;
  }
  const dur = Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : Infinity;
  const target = Math.max(0, Math.min(dur, (audio.currentTime || 0) + deltaSec));
  try {
    audio.currentTime = target;
  } catch {}
  const dirLabel = deltaSec < 0 ? `⏪ -${Math.abs(deltaSec)}s` : `⏩ +${deltaSec}s`;
  const durStr = Number.isFinite(dur) ? ` / ${formatTimeSec(dur)}` : "";
  setStatus(`${dirLabel}（${formatTimeSec(target)}${durStr}）`, "ok");
}

function toggleAudioPlayPause() {
  const audio = $<HTMLAudioElement>("ttsAudio");
  if (!audio || !audio.src) {
    setStatus("请先点「🔊 合成跟读本页」", "warn");
    return;
  }
  if (audio.paused) {
    audio.play().catch(() => {});
  } else {
    audio.pause();
  }
}

function setEnViewMode(mode: "tap" | "edit") {
  enViewMode = mode;
  $("btnEnTapMode").classList.toggle("active", mode === "tap");
  $("btnEnEditMode").classList.toggle("active", mode === "edit");
  $("enTapWrap").style.display = mode === "tap" ? "flex" : "none";
  $("enEditWrap").style.display = mode === "edit" ? "flex" : "none";
  if (mode === "tap") renderEnTapView();
}

function findSentenceAtOffset(text: string, offset: number): string {
  const src = text || "";
  if (!src) return "";
  let start = offset;
  while (start > 0 && !/[.!?\n。！？]/.test(src[start - 1])) start--;
  let end = offset;
  while (end < src.length && !/[.!?\n。！？]/.test(src[end])) end++;
  if (end < src.length && /[.!?。！？]/.test(src[end])) end++;
  return src.slice(start, end).trim();
}

function splitTextIntoBlocks(text: string): string[] {
  const src = (text || "").trim();
  if (!src) return [];
  const rawParas = src.split(/\n+/).map((p) => p.trim()).filter(Boolean);
  const blocks: string[] = [];
  for (const para of rawParas) {
    // Split multi-sentence paragraphs cleanly while preserving abbreviations/decimals/clauses
    const parts: string[] = [];
    let start = 0;
    for (let i = 0; i < para.length; i++) {
      const ch = para[i];
      if ((ch === "." || ch === "!" || ch === "?") && i + 1 < para.length && /\s/.test(para[i + 1])) {
        const before = para.slice(Math.max(0, i - 6), i + 1).toLowerCase();
        const isAbbrev = /(?:e\.g\.|i\.e\.|dr\.|mr\.|ms\.|vs\.|fig\.|no\.|al\.|\d\.)$/.test(before);
        if (!isAbbrev) {
          const seg = para.slice(start, i + 1).trim();
          if (seg) parts.push(seg);
          start = i + 1;
          while (start < para.length && /\s/.test(para[start])) start++;
          i = start - 1;
        }
      }
    }
    const tail = para.slice(start).trim();
    if (tail) parts.push(tail);

    // Merge tiny leading/trailing fragments (< 24 chars) cleanly with neighbor
    for (const seg of parts) {
      if (blocks.length && seg.length < 24 && !seg.startsWith("- ") && !blocks[blocks.length - 1].startsWith("- ")) {
        blocks[blocks.length - 1] += " " + seg;
      } else {
        blocks.push(seg);
      }
    }
  }
  return blocks.length ? blocks : [src];
}

function updateBlockBadge() {
  const b = $("blockBadge");
  if (!enBlocks.length) {
    b.textContent = "块 0/0";
    return;
  }
  b.textContent = `块 ${curBlockIdx + 1}/${enBlocks.length}`;
}

function setActiveBlock(idx: number, scroll = true) {
  if (!enBlocks.length) {
    curBlockIdx = 0;
    updateBlockBadge();
    return;
  }
  curBlockIdx = Math.max(0, Math.min(enBlocks.length - 1, idx));
  updateBlockBadge();
  const view = $("enTapView");
  const nodes = view.querySelectorAll<HTMLElement>(".en-block");
  nodes.forEach((node, i) => {
    const isAct = i === curBlockIdx;
    node.classList.toggle("active", isAct);
    if (isAct && scroll) {
      node.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
    }
  });
}

async function stepBlockFlow(delta: 1 | -1) {
  if (isNavigatingSlide) return;
  if (!curDeckId || !state?.deck) return;
  if (enViewMode !== "tap") setEnViewMode("tap");

  if (!enBlocks.length) {
    // Fallback if empty slide: still flow seamlessly to prev/next slide
    const nextIdx = curSlideIdx + delta;
    if (nextIdx >= 1 && nextIdx <= state.deck.slide_count) {
      isNavigatingSlide = true;
      try {
        await loadBootstrap(curDeckId, nextIdx, false, delta > 0 ? "first" : "last");
      } finally {
        isNavigatingSlide = false;
      }
    }
    return;
  }

  const targetBlock = curBlockIdx + delta;
  if (targetBlock >= 0 && targetBlock < enBlocks.length) {
    setActiveBlock(targetBlock, true);
    const preview = enBlocks[targetBlock].replace(/\s+/g, " ").slice(0, 44);
    setStatus(`${delta > 0 ? "⬇" : "⬆"} 块 ${targetBlock + 1}/${enBlocks.length}：${preview}${enBlocks[targetBlock].length > 44 ? "…" : ""}`, "ok");
    return;
  }

  // Reached end or start of blocks on current slide -> seamlessly flow to next / previous slide!
  if (delta > 0) {
    if (curSlideIdx < state.deck.slide_count) {
      isNavigatingSlide = true;
      try {
        await loadBootstrap(curDeckId, curSlideIdx + 1, false, "first");
        setStatus(`⬇ 切至 ${state?.current_slide?.code || ""} · 块 1`, "ok");
      } finally {
        isNavigatingSlide = false;
      }
    } else {
      setStatus("已到末页末块", "warn");
    }
  } else {
    if (curSlideIdx > 1) {
      isNavigatingSlide = true;
      try {
        await loadBootstrap(curDeckId, curSlideIdx - 1, false, "last");
        setStatus(`⬆ 切至 ${state?.current_slide?.code || ""} · 块 ${curBlockIdx + 1}/${enBlocks.length}`, "ok");
      } finally {
        isNavigatingSlide = false;
      }
    } else {
      setStatus("已到第 1 页第 1 块", "warn");
    }
  }
}

function getPrimaryLang(): string {
  return curActiveRole === "source" ? curSourceLang : curTargetLang;
}

function getCompanionLang(): string {
  return curActiveRole === "source" ? curTargetLang : curSourceLang;
}

function getLangDisplay(code: string): string {
  const c = (code || "en").trim();
  const list = state?.merged_languages || state?.active_model_card?.languages || [];
  const hit = list.find((l: AnyObj) => String(l.code || "").toLowerCase() === c.toLowerCase());
  return hit ? `${hit.name_zh} (${hit.code})` : c.toUpperCase();
}

function getSlideTextForLang(slide: AnyObj | null, langCode: string): string {
  if (!slide) return "";
  const scripts = slide.scripts || {};
  if (scripts[langCode] !== undefined && String(scripts[langCode]).trim()) {
    return String(scripts[langCode]);
  }
  const clow = (langCode || "").toLowerCase();
  for (const k of Object.keys(scripts)) {
    if (k.toLowerCase() === clow && String(scripts[k] || "").trim()) {
      return String(scripts[k]);
    }
  }
  const slot = String(slide.assigned_slot || state?.deck?.primary_slot || "en").toLowerCase();
  if (clow === slot) return String(slide.raw_text || "");
  return "";
}

function normSentence(s: string): string {
  return (s || "").replace(/\s+/g, " ").trim().toLowerCase();
}

function isSentenceFamiliar(text: string): boolean {
  const n = normSentence(text);
  if (!n) return false;
  return familiarSentences.some(
    (f) =>
      normSentence(f.text || "") === n &&
      (!curDeckId || !f.deck_id || (f.deck_id === curDeckId && Number(f.slide_index || 0) === curSlideIdx))
  );
}

function syncEditorsForActiveLanguages(preserveBlockPos: "keep" | "first" | "last" = "keep") {
  const pLang = getPrimaryLang();
  const cLang = getCompanionLang();
  const slide = state?.current_slide || null;

  $("btnSlotSource").textContent = `原文 · ${curSourceLang.toUpperCase()}`;
  $("btnSlotTarget").textContent = `目标 · ${curTargetLang.toUpperCase()}`;
  $("btnSlotSource").classList.toggle("active", curActiveRole === "source");
  $("btnSlotTarget").classList.toggle("active", curActiveRole === "target");

  const roleTag = curActiveRole === "source" ? "原文" : "目标文种";
  const otherTag = curActiveRole === "source" ? "目标文种" : "原文";
  $("primaryScriptLabel").textContent = `${roleTag} · ${getLangDisplay(pLang)}`;
  $("companionScriptLabel").textContent = `${otherTag} · ${getLangDisplay(cLang)}`;

  if (slide) {
    $<HTMLTextAreaElement>("enEditor").value = getSlideTextForLang(slide, pLang);
    $<HTMLTextAreaElement>("zhEditor").value = getSlideTextForLang(slide, cLang);
  }
  updateWordCounters();
  renderEnTapView(preserveBlockPos);
}

function speakActiveBlock() {
  if (!enBlocks.length) {
    setStatus("当前页没有可朗读的文本块。", "warn");
    return;
  }
  const blk = enBlocks[Math.max(0, Math.min(enBlocks.length - 1, curBlockIdx))] || "";
  synthesizeText(blk, getPrimaryLang(), `${state?.current_slide?.code || "slide"}_b${curBlockIdx + 1}`);
}

async function toggleBlockFamiliar(bi: number, forceFamiliar?: boolean) {
  const blk = (enBlocks[bi] || "").trim();
  if (!blk) return;
  try {
    const payload: AnyObj = {
      text: blk,
      deck_id: curDeckId,
      slide_index: curSlideIdx,
      slide_code: state?.current_slide?.code || (curSlideIdx ? `P${String(curSlideIdx).padStart(2, "0")}` : ""),
      lang_code: getPrimaryLang(),
    };
    if (forceFamiliar !== undefined) payload.familiar = forceFamiliar;
    const res = await callTool("app_toggle_familiar_sentence", payload);
    if (res.state_rev) lastStateRev = res.state_rev;
    await refreshFamiliarAndUnfamiliar();
    setStatus(
      res.familiar
        ? `✓ 句 ${bi + 1} 已转熟悉（双击出库）`
        : forceFamiliar === false
        ? `🗑️ 句 ${bi + 1} 已出库`
        : `↺ 句 ${bi + 1} 已退回待练`,
      "ok"
    );
  } catch (err: any) {
    setStatus(`切换单句熟悉状态失败：${err.message}`, "err");
  }
}

function renderEnTapView(preserveBlockPos: "keep" | "first" | "last" = "keep") {
  const view = $("enTapView");
  const txt = ($<HTMLTextAreaElement>("enEditor").value || "").trim();
  if (!txt) {
    enBlocks = [];
    curBlockIdx = 0;
    updateBlockBadge();
    view.innerHTML = `<span class="v-meta">暂无讲稿 · 点「⚡ 本地模型生成」或切「✏️ 编辑」</span>`;
    return;
  }
  enBlocks = splitTextIntoBlocks(txt);
  if (preserveBlockPos === "first") {
    curBlockIdx = 0;
  } else if (preserveBlockPos === "last") {
    curBlockIdx = Math.max(0, enBlocks.length - 1);
  } else {
    curBlockIdx = Math.max(0, Math.min(enBlocks.length - 1, curBlockIdx));
  }
  updateBlockBadge();

  const unfMap = new Map<string, AnyObj>();
  for (const u of unfamiliarWords) {
    unfMap.set(String(u.key || u.term || "").toLowerCase(), u);
  }
  const tokenRx = /[A-Za-z][A-Za-z'’-]*/g;
  const renderBlockText = (btxt: string) => {
    let html = "";
    let last = 0;
    let m: RegExpExecArray | null;
    tokenRx.lastIndex = 0;
    while ((m = tokenRx.exec(btxt)) !== null) {
      if (m.index > last) html += escHtml(btxt.slice(last, m.index));
      const rawWord = m[0];
      const cleanKey = rawWord.replace(/^[^A-Za-z0-9]+|[^A-Za-z0-9]+$/g, "").toLowerCase();
      const hit = unfMap.get(cleanKey);
      const cls = hit
        ? hit.status === "understood"
          ? "word-tok in-unfamiliar-understood"
          : "word-tok in-unfamiliar"
        : "word-tok";
      const tip = hit
        ? hit.status === "understood"
          ? `${hit.term}（已熟悉 · 再单击退回陌生库 · 双击彻底出库）`
          : `${hit.term}: ${hit.zh || "陌生词"}（再单击转熟悉文本 · 双击彻底出库）`
        : `单击将 "${rawWord}" 加入陌生词库（再单击转熟悉 · 双击彻底出库）`;
      html += `<span class="${cls}" data-word="${escHtml(rawWord)}" title="${escHtml(tip)}">${escHtml(rawWord)}</span>`;
      last = m.index + rawWord.length;
    }
    if (last < btxt.length) html += escHtml(btxt.slice(last));
    return html;
  };

  view.innerHTML = enBlocks
    .map((btxt, bi) => {
      const isFam = isSentenceFamiliar(btxt);
      const idxLabel = isFam ? "✓" : String(bi + 1);
      const cls = `en-block ${bi === curBlockIdx ? "active" : ""} ${isFam ? "familiar" : ""}`;
      return (
        `<div class="${cls}" data-bidx="${bi}">` +
        `<span class="en-block-idx" title="${isFam ? "熟悉单句（再点一次可取消）" : `块 ${bi + 1}/${enBlocks.length}（选中后再点一次转熟悉）`}">${idxLabel}</span>` +
        `<span class="en-block-body">${renderBlockText(btxt)}</span>` +
        `<span class="en-block-acts">` +
        `<button type="button" class="en-block-fam" data-bidx="${bi}" title="${isFam ? "取消熟悉单句" : "将本句转化为熟悉文本"}">${isFam ? "✓" : "○"}</button>` +
        `<button type="button" class="en-block-play" data-bidx="${bi}" title="朗读本块 (Enter)">🔊</button>` +
        `</span>` +
        `</div>`
      );
    })
    .join("");

  view.querySelectorAll<HTMLElement>(".en-block").forEach((blkEl) => {
    const bi = parseInt(blkEl.dataset.bidx || "0", 10);
    blkEl.onclick = () => {
      if (bi !== curBlockIdx) {
        setActiveBlock(bi, false);
        return;
      }
      // Debounce single-click so double-click cleanly cancels it without racing
      if (blockClickTimer !== null) window.clearTimeout(blockClickTimer);
      blockClickTimer = window.setTimeout(() => {
        blockClickTimer = null;
        toggleBlockFamiliar(bi);
      }, 220);
    };
    blkEl.ondblclick = (ev) => {
      ev.preventDefault();
      if (blockClickTimer !== null) {
        window.clearTimeout(blockClickTimer);
        blockClickTimer = null;
      }
      try { window.getSelection()?.removeAllRanges(); } catch {}
      setActiveBlock(bi, false);
      const blk = (enBlocks[bi] || "").trim();
      if (blk && isSentenceFamiliar(blk)) {
        toggleBlockFamiliar(bi, false);
      } else {
        setStatus(`句 ${bi + 1} 未入库 · 单击或点 ✓ 转熟悉`, "warn");
      }
    };
  });
  view.querySelectorAll<HTMLButtonElement>(".en-block-fam").forEach((btn) => {
    btn.onclick = (ev) => {
      ev.stopPropagation();
      const bi = parseInt(btn.dataset.bidx || "0", 10);
      setActiveBlock(bi, false);
      toggleBlockFamiliar(bi);
    };
    btn.ondblclick = (ev) => ev.stopPropagation();
  });
  view.querySelectorAll<HTMLButtonElement>(".en-block-play").forEach((btn) => {
    btn.onclick = (ev) => {
      ev.stopPropagation();
      const bi = parseInt(btn.dataset.bidx || "0", 10);
      setActiveBlock(bi, false);
      speakActiveBlock();
    };
    btn.ondblclick = (ev) => ev.stopPropagation();
  });
  view.querySelectorAll<HTMLSpanElement>(".word-tok").forEach((sp) => {
    const resolveWordCtx = () => {
      const blkEl = sp.closest?.(".en-block") as HTMLElement | null;
      const bi = blkEl ? parseInt(blkEl.dataset.bidx || "0", 10) : curBlockIdx;
      return { bi, w: sp.dataset.word || "", sent: enBlocks[bi] || "" };
    };
    sp.onclick = (ev) => {
      ev.stopPropagation();
      if (blockClickTimer !== null) {
        window.clearTimeout(blockClickTimer);
        blockClickTimer = null;
      }
      const { bi, w, sent } = resolveWordCtx();
      setActiveBlock(bi, false);
      // 220ms debounce cleanly separates single-click (add/toggle) from double-click (remove from store)
      if (wordClickTimer !== null) window.clearTimeout(wordClickTimer);
      wordClickTimer = window.setTimeout(() => {
        wordClickTimer = null;
        addClickedWordToUnfamiliar(w, sent);
      }, 220);
    };
    sp.ondblclick = (ev) => {
      ev.stopPropagation();
      ev.preventDefault();
      if (wordClickTimer !== null) {
        window.clearTimeout(wordClickTimer);
        wordClickTimer = null;
      }
      if (blockClickTimer !== null) {
        window.clearTimeout(blockClickTimer);
        blockClickTimer = null;
      }
      try { window.getSelection()?.removeAllRanges(); } catch {}
      const { bi, w } = resolveWordCtx();
      setActiveBlock(bi, false);
      removeDoubleClickedWord(w);
    };
  });
}

function showQuickWordCard(entry: AnyObj | null) {
  const card = $("quickWordCard");
  if (!entry) {
    quickWordActiveKey = "";
    card.classList.remove("open");
    card.innerHTML = "";
    return;
  }
  quickWordActiveKey = String(entry.key || entry.term || "").toLowerCase();
  const hasGloss = Boolean((entry.zh || "").trim() || (entry.explanation || "").trim());
  const glossBadge =
    entry.gloss_status === "agent_explained"
      ? `<span class="badge ok">AI 释义</span>`
      : entry.gloss_status === "verified_pack"
      ? `<span class="badge ok">词库包</span>`
      : entry.gloss_status === "offline_dict"
      ? `<span class="badge ok">离线词典</span>`
      : `<span class="badge warn">未收录</span>`;
  card.innerHTML = `
    <div class="v-head">
      <span><strong>${escHtml(entry.term)}</strong> ${entry.pos ? `<span class="v-meta">(${escHtml(entry.pos)})</span>` : ""} ${entry.ipa ? `<span class="v-ipa">${escHtml(entry.ipa)}</span>` : ""}</span>
      ${glossBadge}
    </div>
    ${entry.zh ? `<div class="v-zh">${escHtml(entry.zh)}</div>` : `<div class="v-meta">未收录 · 点「🤖 语境释义」补充</div>`}
    ${entry.explanation ? `<div class="v-exp">${escHtml(entry.explanation)}</div>` : ""}
    ${entry.usage_note ? `<div class="v-meta">${escHtml(entry.usage_note)}</div>` : ""}
    <div class="v-actions">
      <button type="button" id="qwBtnSay">🔊 读词</button>
      <button type="button" id="qwBtnAsk" class="${hasGloss ? "" : "polish"}" title="按当前演讲原句请求主智能体深度释义">🤖 语境释义</button>
      <button type="button" id="qwBtnView">📌 词库</button>
      <button type="button" id="qwBtnDel">✕ 出库</button>
      <button type="button" id="qwBtnClose">收起</button>
    </div>
  `;
  card.classList.add("open");
  $("qwBtnSay").onclick = () => synthesizeText(entry.term, "en", "unfamiliar_word");
  $("qwBtnAsk").onclick = () => askAgentExplainUnfamiliar(entry);
  $("qwBtnView").onclick = () => {
    activeVocabTab = "unfamiliar";
    renderVocab(state?.vocab);
    $("vocabPane").scrollIntoView?.({ behavior: "smooth", block: "nearest" });
  };
  $("qwBtnDel").onclick = async () => {
    try {
      await callTool("app_remove_unfamiliar", { term_key: entry.key });
      card.classList.remove("open");
      await refreshUnfamiliarOnly();
      setStatus(`已从陌生词库移除「${entry.term}」`, "ok");
    } catch (err: any) {
      setStatus(`移除失败：${err.message}`, "err");
    }
  };
  $("qwBtnClose").onclick = () => card.classList.remove("open");
}

async function addClickedWordToUnfamiliar(word: string, contextSentence: string) {
  const clean = (word || "").replace(/^[^A-Za-z0-9]+|[^A-Za-z0-9]+$/g, "").trim();
  if (!clean || wordActionInFlight) return;
  wordActionInFlight = true;
  try {
    const res = await callTool("app_add_unfamiliar", {
      term: clean,
      deck_id: curDeckId,
      slide_index: curSlideIdx,
      slide_code: state?.current_slide?.code || (curSlideIdx ? `P${String(curSlideIdx).padStart(2, "0")}` : ""),
      context_sentence: contextSentence,
      toggle_on_repeat: true,
    });
    if (res.state_rev) lastStateRev = res.state_rev;
    await refreshFamiliarAndUnfamiliar();
    if (res.action === "marked_familiar") {
      showQuickWordCard(res.entry);
      setStatus(`✓ 「${res.entry.term}」已转熟悉（双击出库）`, "ok");
    } else if (res.action === "reverted_learning") {
      showQuickWordCard(res.entry);
      setStatus(`↺ 「${res.entry.term}」已退回陌生库（双击出库）`, "ok");
    } else {
      showQuickWordCard(res.entry);
      const briefZh = res.entry.zh ? String(res.entry.zh).slice(0, 40) : "未收录";
      setStatus(`📌 入库「${res.entry.term}」· ${briefZh}`, "ok");
    }
  } catch (err: any) {
    setStatus(`更新词库失败：${err.message}`, "err");
  } finally {
    wordActionInFlight = false;
  }
}

async function removeDoubleClickedWord(word: string) {
  const clean = (word || "").replace(/^[^A-Za-z0-9]+|[^A-Za-z0-9]+$/g, "").trim();
  if (!clean || wordActionInFlight) return;
  const key = clean.toLowerCase();
  const existed = unfamiliarWords.find((u) => String(u.key || u.term || "").toLowerCase() === key);
  if (!existed) {
    setStatus(`「${clean}」未入库 · 单击入库`, "warn");
    return;
  }
  wordActionInFlight = true;
  try {
    const res = await callTool("app_remove_unfamiliar", { term_key: existed.key || key });
    if (res.state_rev) lastStateRev = res.state_rev;
    if (quickWordActiveKey === key || quickWordActiveKey === String(existed.key || "").toLowerCase()) {
      showQuickWordCard(null);
    }
    await refreshFamiliarAndUnfamiliar();
    setStatus(`🗑️ 已出库「${existed.term || clean}」`, "ok");
  } catch (err: any) {
    setStatus(`双击出库失败：${err.message}`, "err");
  } finally {
    wordActionInFlight = false;
  }
}

async function askAgentExplainUnfamiliar(singleEntry?: AnyObj) {
  const targets = singleEntry
    ? [singleEntry]
    : unfamiliarWords.filter(
        (u) => u.status !== "understood" && (u.gloss_status === "pending_explain" || (!u.zh && !u.explanation))
      );
  if (!targets.length) {
    setStatus(
      unfamiliarWords.some((u) => u.status !== "understood")
        ? "当前词条均已有离线释义 · 点单词卡「🤖 语境释义」可按原句深解"
        : "无未收录词 · 单击正文词入库",
      "warn"
    );
    return;
  }
  const list = targets.slice(0, 15);
  const lines = list
    .map(
      (u, idx) =>
        `${idx + 1}. **${u.term}** (${u.slide_code || "current"})${u.context_sentence ? ` — 原句: "${u.context_sentence}"` : ""}`
    )
    .join("\n");
  const promptText =
    `请帮我理解以下我加入 Prepare for Speech「陌生词库」的英文原词，结合演讲原句给出准确的 IPA 音标、重音划分、词性、精准中文释义、语境理解说明和口语读法/用法提示：\n\n${lines}\n\n` +
    `完成后请直接调用 MCP 工具 \`explain_unfamiliar_words(entries=[{term, ipa, stress, pos, zh, explanation, usage_note}, ...])\` 将释义回写到右侧陌生词库中。`;

  if (transportMode === "mcp" && mcpApp) {
    const caps = mcpApp.getHostCapabilities() as AnyObj | undefined;
    if (caps?.message) {
      try {
        await mcpApp.sendMessage({ role: "user", content: [{ type: "text", text: promptText }] });
        setStatus(`已发 ${list.length} 词给主智能体，完成后自动同步`, "ok");
        return;
      } catch {}
    }
  }
  const cp = await copyTextReliably(promptText);
  if (cp.ok) {
    setStatus(`已复制 ${list.length} 词释义指令，发给主智能体后自动同步`, "ok");
  } else {
    setStatus(`请让主智能体调用 explain_unfamiliar_words 补充 ${list.length} 词`, "warn");
  }
}

async function refreshFamiliarAndUnfamiliar() {
  try {
    const [uRes, fRes] = await Promise.all([
      callTool("app_list_unfamiliar", {}),
      callTool("app_list_familiar", {}),
    ]);
    unfamiliarWords = uRes.entries || [];
    familiarSentences = fRes.sentences || [];
    if (fRes.state_rev) lastStateRev = fRes.state_rev;
    else if (uRes.state_rev) lastStateRev = uRes.state_rev;
    renderEnTapView("keep");
    renderVocab(state?.vocab);
  } catch {}
}

async function refreshUnfamiliarOnly() {
  await refreshFamiliarAndUnfamiliar();
}

function renderPromptSettings() {
  const ps = state?.config?.prompt_settings || {};
  $<HTMLTextAreaElement>("sysPromptTrans").value = ps.translation_system_prompt || "";
  $<HTMLTextAreaElement>("sysPromptDraft").value = ps.speech_draft_system_prompt || "";
  $<HTMLTextAreaElement>("sysPromptPolish").value = ps.polish_system_prompt || "";
  $<HTMLInputElement>("chkForceSysPrompt").checked = Boolean(ps.force_system_prompt);
}

function renderAudioStackProbe(probe: AnyObj | null) {
  const box = $("audioStackProbeBox");
  if (!box || !probe) return;
  const provs = probe.providers || {};
  const cal = probe.calibration || {};
  const labelMap: Record<string, string> = {
    qwen3_local: "Qwen3-TTS (GPU)",
    kokoro_cpu: "Kokoro 82M (CPU)",
    edge_tts: "Edge-TTS (云端)",
    openai_compat: "OpenAI 兼容 TTS",
    system_os: "系统语音兜底",
  };
  const cards = Object.keys(labelMap).map((k) => {
    const p = provs[k] || {};
    const ok = Boolean(p.available);
    const sub =
      k === "qwen3_local"
        ? ok
          ? `${p.gpu?.device || "在线"} · ${p.model_loaded ? "已驻留" : "待机"}`
          : p.can_auto_spawn
          ? "离线（可按需拉起）"
          : "离线"
        : k === "kokoro_cpu"
        ? ok
          ? `就绪 (${p.voice || "am_michael"})`
          : p.package_installed
          ? "缺 ONNX/Voices 路径"
          : "未安装 kokoro-onnx"
        : k === "edge_tts"
        ? ok
          ? "已安装可用"
          : "未安装 edge-tts"
        : k === "openai_compat"
        ? ok
          ? `${p.model || "tts-1"} 就绪`
          : "未配置 Base URL / Key"
        : ok
        ? String(p.detail || "可用")
        : "不可用";
    return `<div class="probe-pill"><div><strong>${escHtml(labelMap[k])}</strong> <span class="badge ${ok ? "ok" : ""}">${ok ? "可用" : "未就绪"}</span></div><div class="v-meta">${escHtml(sub)}</div></div>`;
  });
  const calOk = Boolean(cal.ffmpeg_available);
  const calDetail = calOk
    ? `推荐: ${cal.recommended_backend} · loudnorm:${cal.loudnorm_available ? "✓" : "✕"} · mp3:${cal.mp3_encoder_available ? "✓" : "✕"}`
    : "未检出 ffmpeg（将自动走 none 原速）";
  cards.push(
    `<div class="probe-pill"><div><strong>音频校正组件</strong> <span class="badge ${calOk ? "ok" : "warn"}">${escHtml(cal.recommended_backend || "none")}</span></div><div class="v-meta">${escHtml(calDetail)}</div></div>`
  );
  box.innerHTML = cards.join("");
}

function renderAdvancedSettings() {
  const cfg = state?.config || {};
  const isAdv = Boolean(cfg.advanced_mode);
  $<HTMLInputElement>("chkAdvancedMode").checked = isAdv;
  $("advancedConfigPanel").classList.toggle("open", isAdv);
  $("advModeBadge").textContent = isAdv ? "高级 DIY 已开启" : "基础模式";
  $("advModeBadge").className = isAdv ? "badge ok" : "badge";

  const srv = cfg.server_defaults || {};
  $<HTMLInputElement>("advWebHost").value = srv.local_web_host || "127.0.0.1";
  $<HTMLInputElement>("advWebPort").value = String(srv.local_web_port || 18560);

  const tts = cfg.tts_defaults || {};
  $<HTMLInputElement>("advTtsHost").value = tts.service_host || "127.0.0.1";
  $<HTMLInputElement>("advTtsPort").value = String(tts.service_port || 5055);
  $<HTMLInputElement>("advTtsUrl").value = tts.service_url || "http://127.0.0.1:5055";
  $<HTMLSelectElement>("advTtsProvider").value = tts.provider || "auto";
  $<HTMLInputElement>("advTtsFallbackOrder").value = Array.isArray(tts.fallback_order)
    ? tts.fallback_order.join(", ")
    : "qwen3_local, kokoro_cpu, edge_tts, openai_compat, system_os";
  $<HTMLInputElement>("advQwenPyExe").value = tts.tts_python_exe || "";
  $<HTMLInputElement>("advQwenScript").value = tts.tts_server_script || "";
  $<HTMLInputElement>("advQwenModel").value = tts.qwen3_model_path || "";
  $<HTMLSelectElement>("advQwenDevice").value = tts.qwen3_device || "auto";
  $<HTMLInputElement>("chkAdvAutoSpawn").checked = Boolean(tts.auto_spawn);
  const ev = tts.edge_voices || {};
  $<HTMLInputElement>("advEdgeEn").value = ev.en || "en-US-AndrewNeural";
  $<HTMLInputElement>("advEdgeZh").value = ev.zh || "zh-CN-XiaoxiaoNeural";
  $<HTMLInputElement>("advKokoroModel").value = tts.kokoro_model_path || "";
  $<HTMLInputElement>("advKokoroVoices").value = tts.kokoro_voices_path || "";
  $<HTMLInputElement>("advKokoroVoice").value = tts.kokoro_voice || "am_michael";
  $<HTMLInputElement>("advOaiUrl").value = tts.openai_base_url || "";
  $<HTMLInputElement>("advOaiModel").value = tts.openai_model || "tts-1";
  $<HTMLInputElement>("advOaiVoice").value = tts.openai_voice || "alloy";
  $<HTMLInputElement>("advOaiKeyEnv").value = tts.openai_api_key_env || "";

  const cal = cfg.calibration_defaults || {};
  $<HTMLSelectElement>("advCalBackend").value = cal.backend || "auto";
  $<HTMLSelectElement>("advCalFmt").value = cal.output_format || "mp3_64k";
  $<HTMLInputElement>("chkAdvCalEnabled").checked = cal.enabled !== false;
  $<HTMLInputElement>("advCalMinTempo").value = String(cal.min_tempo ?? 0.78);
  $<HTMLInputElement>("advCalMaxTempo").value = String(cal.max_tempo ?? 1.22);
  $<HTMLInputElement>("chkAdvLoudNorm").checked = cal.loudness_normalize !== false;
  $<HTMLInputElement>("advCalLufs").value = String(cal.target_lufs ?? -18);
  $<HTMLInputElement>("advFfmpegPath").value = cal.ffmpeg_path || "";

  if (state?.tts_status) {
    renderAudioStackProbe(state.tts_status);
  }
}

function renderModelCardDropdowns() {
  if (!state) return;
  const card = state.active_model_card;
  const allCards = state.model_cards || [];
  const mergedLangs: AnyObj[] = state.merged_languages || card.languages || [];

  $("cardLabel").textContent = `目标文种：`;

  const cardSel = $<HTMLSelectElement>("cardSelect");
  cardSel.innerHTML = allCards
    .map((c: AnyObj) => `<option value="${escHtml(c.id)}" ${c.id === card.id ? "selected" : ""}>${escHtml(c.display_name)} (${Number(c.language_count) || 0}语 · ${escHtml(c.billing_tier)})</option>`)
    .join("");

  const ep = card.endpoint || {};
  $<HTMLInputElement>("epBaseUrl").value = ep.base_url || "";
  $<HTMLInputElement>("epModelId").value = ep.model_id || "";
  $<HTMLInputElement>("epKeyEnv").value = ep.api_key_env || "";
  $<HTMLInputElement>("epRps").value = String(ep.rate_limit_rps || 5);

  curSourceLang = state.deck?.source_lang || state.deck?.primary_slot || curSourceLang || "en";
  curTargetLang = state.deck?.target_lang || (curSourceLang === "en" ? "zh" : "en");
  curActiveRole = state.deck?.active_role === "target" ? "target" : "source";

  const groups: Record<string, AnyObj[]> = { preset: [], core: [], dialect_or_ethnic: [] };
  for (const l of mergedLangs) {
    (groups[l.group || "core"] || groups.core).push(l);
  }
  const buildGroupedLangOpts = (selectedCode: string, includeTtsTag: boolean) => {
    const mk = (arr: AnyObj[]) =>
      arr
        .map((l) => {
          const extra = includeTtsTag ? ` [${l.tts_lang ? "🔊" : "文"}]` : "";
          const sel = String(l.code || "").toLowerCase() === String(selectedCode || "").toLowerCase() ? "selected" : "";
          return `<option value="${escHtml(l.code)}" ${sel}>${escHtml(l.name_zh)} · ${escHtml(l.name_en)} (${escHtml(l.code)})${extra}</option>`;
        })
        .join("");
    return (
      `<optgroup label="预设中/英">${mk(groups.preset)}</optgroup>` +
      `<optgroup label="已合并注册卡核心语种 (${groups.core.length})">${mk(groups.core)}</optgroup>` +
      (groups.dialect_or_ethnic.length ? `<optgroup label="方言/民族语 (${groups.dialect_or_ethnic.length})">${mk(groups.dialect_or_ethnic)}</optgroup>` : "")
    );
  };

  $<HTMLSelectElement>("sourceLangSelect").innerHTML = buildGroupedLangOpts(curSourceLang, false);
  $<HTMLSelectElement>("transLangSelect").innerHTML = buildGroupedLangOpts(curTargetLang, true);

  // Sync PDF export language selectors directly with the merged registered-card languages & binary role
  const defPdfPrimary = getPrimaryLang();
  const defPdfCompanion = getCompanionLang();
  const pdfPriSel = $<HTMLSelectElement>("pdfPrimaryLangSelect");
  const pdfCompSel = $<HTMLSelectElement>("pdfCompanionLangSelect");
  const keepPri = pdfLangManualOverride && pdfPriSel.value ? pdfPriSel.value : defPdfPrimary;
  const keepComp = pdfLangManualOverride && pdfCompSel.value ? pdfCompSel.value : defPdfCompanion;
  pdfPriSel.innerHTML = buildGroupedLangOpts(keepPri, false);
  pdfCompSel.innerHTML = buildGroupedLangOpts(keepComp, false);
  $("pdfCompanionWrap").style.display = $<HTMLSelectElement>("pdfModeSelect").value === "bilingual_handout" ? "inline-flex" : "none";

  const ttsLangSel = $<HTMLSelectElement>("ttsLangSelect");
  const ttsLangs = mergedLangs.filter((l: AnyObj) => l.tts_lang);
  const defTtsLang = state.config?.tts_defaults?.default_lang || "en";
  ttsLangSel.innerHTML = ttsLangs
    .map((l: AnyObj) => `<option value="${escHtml(l.code)}" ${l.code === defTtsLang ? "selected" : ""}>${escHtml(l.name_zh)} (${escHtml(l.code)})</option>`)
    .join("");

  const spkSel = $<HTMLSelectElement>("ttsSpeakerSelect");
  const defSpk = state.config?.tts_defaults?.speaker || "Aiden";
  spkSel.innerHTML = (state.tts_speakers || [])
    .map((s: AnyObj) => `<option value="${escHtml(s.id)}" ${s.id === defSpk ? "selected" : ""}>${escHtml(s.label)}</option>`)
    .join("");

  const wpmVal = state.config?.tts_defaults?.target_wpm;
  if (wpmVal !== undefined && wpmVal !== null) {
    const wpmSel = $<HTMLSelectElement>("ttsWpmSelect");
    const targetStr = String(Math.round(Number(wpmVal)));
    if (Array.from(wpmSel.options || []).some((o) => o.value === targetStr)) {
      wpmSel.value = targetStr;
    }
  }
  const pd = state.config?.polish_defaults || {};
  if (pd.img_radius !== undefined) $<HTMLInputElement>("polishImgRad").value = String(pd.img_radius);
  if (pd.text_radius !== undefined) $<HTMLInputElement>("polishTxtRad").value = String(pd.text_radius);
  renderPromptSettings();
  renderAdvancedSettings();
}

function renderTtsBadge(ts: AnyObj | null) {
  const b = $("ttsBadge");
  const unloadBtn = $<HTMLButtonElement>("btnTtsUnload");
  if (!ts) {
    b.className = "badge warn";
    b.textContent = "TTS 状态未知";
    if (unloadBtn) unloadBtn.disabled = true;
    return;
  }
  const calTag = ts.calibration?.recommended_backend ? ` · 校正:${ts.calibration.recommended_backend.replace("ffmpeg_", "")}` : "";
  if (unloadBtn) {
    unloadBtn.disabled = !ts.online;
    unloadBtn.title = ts.online ? "释放本地 Qwen3-TTS GPU 显存" : "当前未运行本地 GPU Qwen3-TTS，无需释放显存";
  }
  if (ts.online) {
    const g = ts.gpu || {};
    if (ts.busy) {
      b.className = "badge warn";
      b.textContent = `Qwen3 合成中: ${ts.busy_label || "..."}`;
    } else if (ts.model_loaded) {
      b.className = "badge ok";
      b.textContent = `Qwen3 GPU (${g.vram_allocated_gb ?? 0}GB)${calTag}`;
    } else {
      b.className = "badge ok";
      b.textContent = `Qwen3 待机 · ${g.device || "GPU"}${calTag}`;
    }
    return;
  }
  const readyProv = ts.active_ready_provider;
  const provLabels: Record<string, string> = {
    kokoro_cpu: "Kokoro CPU 就绪",
    edge_tts: "Edge-TTS 云端就绪",
    openai_compat: "OpenAI TTS 就绪",
    system_os: "系统语音兜底就绪",
  };
  if (readyProv && provLabels[readyProv]) {
    b.className = "badge ok";
    b.textContent = `${provLabels[readyProv]}${calTag}`;
    return;
  }
  b.className = "badge warn";
  b.textContent = `TTS 待机/未配置${calTag}`;
}

function renderVocab(vocab: AnyObj | null) {
  const acad = vocab?.academic_advanced || [];
  const dom = vocab?.domain_terms || [];
  const packs = state?.lexicon_packs || [];
  const learningWords = unfamiliarWords.filter((u) => u.status !== "understood");
  const famWords = unfamiliarWords.filter((u) => u.status === "understood");
  const famTotal = famWords.length + familiarSentences.length;
  $("cntUnfamiliar").textContent = String(learningWords.length);
  $("cntFamiliar").textContent = String(famTotal);
  $("cntAcademic").textContent = String(acad.length);
  $("cntDomain").textContent = String(dom.length);
  $("cntPacks").textContent = String(packs.length);

  $("tabUnfamiliar").classList.toggle("active", activeVocabTab === "unfamiliar");
  $("tabFamiliar").classList.toggle("active", activeVocabTab === "familiar");
  $("tabAcademic").classList.toggle("active", activeVocabTab === "academic");
  $("tabDomain").classList.toggle("active", activeVocabTab === "domain");
  $("tabPacks").classList.toggle("active", activeVocabTab === "packs");

  $("unfamiliarToolbar").style.display = activeVocabTab === "unfamiliar" ? "flex" : "none";
  $("familiarToolbar").style.display = activeVocabTab === "familiar" ? "flex" : "none";
  $("vocabPane").style.display = activeVocabTab === "packs" ? "none" : "block";
  $("packsPane").style.display = activeVocabTab === "packs" ? "flex" : "none";

  if (activeVocabTab === "familiar") {
    const grid = $("vocabGrid");
    const slideOnly = $<HTMLInputElement>("chkFamiliarSlideOnly").checked;
    let wItems = famWords.slice();
    let sItems = familiarSentences.slice();
    if (slideOnly && curDeckId) {
      wItems = wItems.filter((u) => u.deck_id === curDeckId && Number(u.slide_index) === curSlideIdx);
      sItems = sItems.filter((s) => s.deck_id === curDeckId && Number(s.slide_index) === curSlideIdx);
    }
    $("famSummaryHint").textContent = `词 ${wItems.length} · 句 ${sItems.length}`;
    if (!wItems.length && !sItems.length) {
      grid.innerHTML = `<div class="v-meta" style="padding:8px;">暂无熟悉文本 · 再击已入库词或单句（/ ✓）加入</div>`;
      return;
    }
    const wordCards = wItems
      .map(
        (it: AnyObj) => `
      <div class="v-item">
        <div class="v-head">
          <span class="v-term">${escHtml(it.term)}</span>
          <span class="badge ok">✓ 熟悉单词</span>
        </div>
        ${it.ipa ? `<div class="v-ipa">${escHtml(it.ipa)}</div>` : ""}
        <div class="v-zh">${escHtml(it.zh || "—")}</div>
        <div class="v-meta">${it.slide_code ? `页 ${escHtml(it.slide_code)}` : ""}</div>
        <div class="v-actions">
          <button type="button" class="btn-say-word" data-term="${escHtml(it.term)}">🔊 读词</button>
          <button type="button" class="btn-fam-word-back" data-key="${escHtml(it.key)}">↺ 退回待学</button>
        </div>
      </div>`
      )
      .join("");
    const sentCards = sItems
      .map(
        (it: AnyObj) => `
      <div class="v-item" style="grid-column:1 / -1;">
        <div class="v-head">
          <span class="badge ok">✓ 熟悉单句 · ${escHtml(it.slide_code || "")} (${escHtml(it.lang_code || "en")})</span>
          <div class="v-actions" style="margin:0;">
            <button type="button" class="btn-say-sent" data-sent="${escHtml(it.text)}" data-lang="${escHtml(it.lang_code || "en")}">🔊 读句</button>
            <button type="button" class="btn-fam-sent-del" data-key="${escHtml(it.key)}">↺ 退回待学</button>
          </div>
        </div>
        <div style="font-size:12.5px;line-height:1.5;">${escHtml(it.text)}</div>
      </div>`
      )
      .join("");
    grid.innerHTML = wordCards + sentCards;
    grid.querySelectorAll<HTMLButtonElement>(".btn-say-word").forEach((b) => {
      b.onclick = () => synthesizeText(b.dataset.term || "", "en", "familiar_word");
    });
    grid.querySelectorAll<HTMLButtonElement>(".btn-say-sent").forEach((b) => {
      b.onclick = () => synthesizeText(b.dataset.sent || "", b.dataset.lang || "en", "familiar_sent");
    });
    grid.querySelectorAll<HTMLButtonElement>(".btn-fam-word-back").forEach((b) => {
      b.onclick = async () => {
        await callTool("app_toggle_unfamiliar_status", { term_key: b.dataset.key, status: "learning" }).catch(() => {});
        await refreshFamiliarAndUnfamiliar();
      };
    });
    grid.querySelectorAll<HTMLButtonElement>(".btn-fam-sent-del").forEach((b) => {
      b.onclick = async () => {
        await callTool("app_remove_familiar_sentence", { sentence_key: b.dataset.key }).catch(() => {});
        await refreshFamiliarAndUnfamiliar();
      };
    });
    return;
  }

  if (activeVocabTab === "packs") {
    const listEl = $("packsList");
    const od = state?.offline_dict;
    const odBanner = od?.available
      ? `<div class="v-item" style="flex-direction:row;align-items:center;justify-content:space-between;">
          <span><strong>📖 内置离线英汉词典</strong> <span class="badge ok">${escHtml(od.license || "MIT")}</span></span>
          <span class="v-meta">${escHtml(od.source_id)} · ${od.size_kb || 0} KB（秒查免 Token）</span>
        </div>`
      : "";
    listEl.innerHTML =
      odBanner +
      packs
        .map(
          (p: AnyObj) => `
      <label class="v-item" style="flex-direction:row;align-items:center;justify-content:space-between;cursor:pointer;">
        <span>
          <input type="checkbox" class="pack-chk" data-pid="${escHtml(p.id)}" ${p.enabled ? "checked" : ""} />
          <strong>${escHtml(p.name)}</strong>
          <span class="badge">${escHtml(p.category)} · ${escHtml(p.level)}</span>
        </span>
        <span class="v-meta">${p.entry_count} 词 (${escHtml(p.origin)})</span>
      </label>`
        )
        .join("");
    listEl.querySelectorAll<HTMLInputElement>(".pack-chk").forEach((chk) => {
      chk.onchange = async () => {
        const ids = Array.from(listEl.querySelectorAll<HTMLInputElement>(".pack-chk"))
          .filter((c) => c.checked)
          .map((c) => c.dataset.pid!);
        try {
          await callTool("app_toggle_lexicon_packs", { pack_ids: ids });
          await refreshVocabOnly();
          setStatus(`已更新启用词库包（${ids.length} 个生效）`, "ok");
        } catch (err: any) {
          setStatus(`切换词库失败：${err.message}`, "err");
        }
      };
    });
    return;
  }

  if (activeVocabTab === "unfamiliar") {
    const grid = $("vocabGrid");
    const slideOnly = $<HTMLInputElement>("chkUnfamiliarSlideOnly").checked;
    const hideUnderstood = $<HTMLInputElement>("chkHideUnderstood").checked;
    let items = unfamiliarWords.slice();
    if (slideOnly && curDeckId) {
      items = items.filter((u) => u.deck_id === curDeckId && Number(u.slide_index) === curSlideIdx);
    }
    if (hideUnderstood) {
      items = items.filter((u) => u.status !== "understood");
    }
    if (!items.length) {
      grid.innerHTML = `<div class="v-meta" style="padding:8px;">暂无词条 · 单击正文词入库 / 再击转熟 / 双击出库</div>`;
      return;
    }
    grid.innerHTML = items
      .map((it: AnyObj) => {
        const isDone = it.status === "understood";
        const badgeHtml = isDone
          ? `<span class="badge ok">✓ 已熟悉</span>`
          : it.gloss_status === "agent_explained"
          ? `<span class="badge ok">AI 释义</span>`
          : it.gloss_status === "verified_pack"
          ? `<span class="badge ok">词库包</span>`
          : it.gloss_status === "offline_dict"
          ? `<span class="badge ok">离线词典</span>`
          : `<span class="badge warn">未收录</span>`;
        return `
      <div class="v-item ${isDone ? "mastered" : ""}">
        <div class="v-head">
          <span class="v-term">${escHtml(it.term)} ${it.pos ? `<span class="v-meta">(${escHtml(it.pos)})</span>` : ""}</span>
          ${badgeHtml}
        </div>
        ${it.ipa || it.stress ? `<div class="v-ipa">${escHtml(it.ipa || "")}${it.stress ? " · " + escHtml(it.stress) : ""}</div>` : ""}
        <div class="v-zh">${escHtml(it.zh || "未收录 · 点上方「🤖 补全未收录词」")}</div>
        ${it.explanation ? `<div class="v-exp">${escHtml(it.explanation)}</div>` : ""}
        ${it.usage_note ? `<div class="v-meta">用法：${escHtml(it.usage_note)}</div>` : ""}
        <div class="v-meta">${it.slide_code ? `页 ${escHtml(it.slide_code)} · ` : ""}点查 ${it.lookup_count || 1} 次${it.context_sentence ? ` · ${escHtml(it.context_sentence.slice(0, 72))}` : ""}</div>
        <div class="v-actions">
          <button type="button" class="btn-say-word" data-term="${escHtml(it.term)}">🔊 读词</button>
          ${it.context_sentence ? `<button type="button" class="btn-jump-sent" data-sent="${escHtml(it.context_sentence)}">↗ 原句</button>` : ""}
          <button type="button" class="btn-unf-status" data-key="${escHtml(it.key)}" data-st="${isDone ? "learning" : "understood"}">${isDone ? "↺ 重学" : "✓ 已理解"}</button>
          <button type="button" class="btn-unf-del" data-key="${escHtml(it.key)}">✕ 移除</button>
        </div>
      </div>`;
      })
      .join("");

    grid.querySelectorAll<HTMLButtonElement>(".btn-say-word").forEach((b) => {
      b.onclick = () => synthesizeText(b.dataset.term || "", "en", "unfamiliar_word");
    });
    grid.querySelectorAll<HTMLButtonElement>(".btn-jump-sent").forEach((b) => {
      b.onclick = () => {
        const sent = b.dataset.sent || "";
        setEnViewMode("edit");
        const ed = $<HTMLTextAreaElement>("enEditor");
        const pos = ed.value.indexOf(sent.slice(0, 32));
        if (pos >= 0) {
          ed.focus();
          ed.setSelectionRange(pos, Math.min(ed.value.length, pos + sent.length));
          setStatus(`已定位原句，可点击「🎯 读选中句」单独跟读。`, "ok");
        }
      };
    });
    grid.querySelectorAll<HTMLButtonElement>(".btn-unf-status").forEach((b) => {
      b.onclick = async () => {
        try {
          await callTool("app_toggle_unfamiliar_status", { term_key: b.dataset.key, status: b.dataset.st });
          await refreshUnfamiliarOnly();
        } catch (err: any) {
          setStatus(`更新陌生词状态失败：${err.message}`, "err");
        }
      };
    });
    grid.querySelectorAll<HTMLButtonElement>(".btn-unf-del").forEach((b) => {
      b.onclick = async () => {
        try {
          await callTool("app_remove_unfamiliar", { term_key: b.dataset.key });
          await refreshUnfamiliarOnly();
        } catch (err: any) {
          setStatus(`移除陌生词失败：${err.message}`, "err");
        }
      };
    });
    return;
  }

  const items = activeVocabTab === "academic" ? acad : dom;
  const grid = $("vocabGrid");
  if (!items.length) {
    grid.innerHTML = `<div class="v-meta" style="padding:8px;">本页无匹配 · 可在「词库包管理」启用更多词库</div>`;
    return;
  }
  grid.innerHTML = items
    .map(
      (it: AnyObj) => `
    <div class="v-item ${it.mastered ? "mastered" : ""}">
      <div class="v-head">
        <span class="v-term">${escHtml(it.term)}</span>
        <span class="badge">${escHtml(it.pack_level || it.source)}</span>
      </div>
      ${it.ipa || it.stress ? `<div class="v-ipa">${escHtml(it.ipa || "")}${it.stress ? " · " + escHtml(it.stress) : ""}</div>` : ""}
      <div class="v-zh">${escHtml(it.zh || "未收录")}</div>
      <div class="v-meta">来源: ${escHtml(it.source)} · 句 #${((it.sentence_indices || [0])[0] ?? 0) + 1}</div>
      <div class="v-actions">
        <button type="button" class="btn-say-word" data-term="${escHtml(it.term)}">🔊 读词</button>
        <button type="button" class="btn-jump-sent" data-sent="${escHtml(it.example_sentence || "")}">↗ 原句</button>
        <button type="button" class="btn-master-word" data-key="${escHtml(it.key)}" data-m="${it.mastered ? "0" : "1"}">${it.mastered ? "取消掌握" : "✓ 已掌握"}</button>
      </div>
    </div>`
    )
    .join("");

  grid.querySelectorAll<HTMLButtonElement>(".btn-say-word").forEach((b) => {
    b.onclick = () => synthesizeText(b.dataset.term || "", "en", "vocab");
  });
  grid.querySelectorAll<HTMLButtonElement>(".btn-jump-sent").forEach((b) => {
    b.onclick = () => {
      const sent = b.dataset.sent || "";
      const ed = $<HTMLTextAreaElement>("enEditor");
      const pos = ed.value.indexOf(sent.slice(0, 32));
      if (pos >= 0) {
        ed.focus();
        ed.setSelectionRange(pos, Math.min(ed.value.length, pos + sent.length));
        setStatus(`已定位原句，可点击「🎯 读选中句」单独跟读。`, "ok");
      }
    };
  });
  grid.querySelectorAll<HTMLButtonElement>(".btn-master-word").forEach((b) => {
    b.onclick = async () => {
      try {
        await callTool("app_toggle_mastered", { term_key: b.dataset.key, mastered: b.dataset.m === "1" });
        await refreshVocabOnly();
      } catch (err: any) {
        setStatus(`更新掌握状态失败：${err.message}`, "err");
      }
    };
  });
}

function updateWordCounters() {
  const enVal = $<HTMLTextAreaElement>("enEditor").value;
  const zhVal = $<HTMLTextAreaElement>("zhEditor").value;
  const w = countEnWords(enVal);
  const wpm = parseFloat($<HTMLSelectElement>("ttsWpmSelect").value) || 125;
  const sec = Math.round((w / wpm) * 60);
  $("enMeta").textContent = `${w} words (~${sec}s @ ${wpm} wpm)`;
  $("zhMeta").textContent = `${zhVal.replace(/\s+/g, "").length} 字`;
}

async function loadSlideImage(deckId: string, idx: number) {
  const img = $<HTMLImageElement>("slideImg");
  const empty = $("slideEmpty");
  try {
    const res = await callTool("app_get_slide_image", { deck_id: deckId, slide_index: idx });
    if (res.available && res.data_url) {
      img.src = res.data_url;
      img.style.display = "block";
      empty.style.display = "none";
      return;
    }
  } catch {}
  img.style.display = "none";
  empty.style.display = "block";
  const rStatus = state?.deck?.render_status || "not_available";
  empty.innerHTML =
    `<div>无预览图（<code>${escHtml(rStatus)}</code>），文本与讲稿正常</div>` +
    (rStatus === "not_available"
      ? `<div style="margin-top:6px;"><button type="button" id="btnOpenRenderGuide">🔧 启用预览图渲染引导</button></div>`
      : "");
  const btn = document.getElementById("btnOpenRenderGuide");
  if (btn) btn.onclick = () => openRendererGuideModal();
}

async function refreshVocabOnly() {
  if (!curDeckId) return;
  const res = await callTool("app_extract_vocab", {
    deck_id: curDeckId,
    slide_index: curSlideIdx,
    include_heuristic: $<HTMLInputElement>("chkHeuristic").checked,
    hide_mastered: $<HTMLInputElement>("chkHideMastered").checked,
  });
  renderVocab(res);
}

async function loadBootstrap(deckId = "", slideIndex = 1, silent = false, blockPos: "keep" | "first" | "last" = "first") {
  try {
    state = await callTool("app_get_bootstrap", { deck_id: deckId, slide_index: slideIndex });
    if (state.state_rev) lastStateRev = state.state_rev;
    unfamiliarWords = state.unfamiliar_vocab || [];
    familiarSentences = state.familiar_sentences || [];
    renderModelCardDropdowns();
    renderTtsBadge(state.tts_status);

    const deckSel = $<HTMLSelectElement>("deckSelect");
    const decks = state.decks || [];
    deckSel.innerHTML = decks.length
      ? decks.map((d: AnyObj) => `<option value="${escHtml(d.deck_id)}" ${d.deck_id === state?.deck?.deck_id ? "selected" : ""}>${escHtml(d.deck_name)} (${d.slide_count}页)</option>`).join("")
      : `<option value="">（尚未导入 PPTX）</option>`;

    const deck = state.deck;
    const slide = state.current_slide;
    if (!deck || !slide) {
      curDeckId = "";
      $("slotBadge").textContent = "待导入 PPTX";
      $("slideSelect").innerHTML = "";
      $("slideImg").style.display = "none";
      $("slideEmpty").style.display = "block";
      syncEditorsForActiveLanguages("first");
      renderVocab(null);
      if (!silent) setStatus("就绪 · 点「+ 导入 PPTX」开始", "ok");
      return;
    }

    const slideChanged = curDeckId !== deck.deck_id || curSlideIdx !== slide.index;
    curDeckId = deck.deck_id;
    curSlideIdx = slide.index;

    const slideSel = $<HTMLSelectElement>("slideSelect");
    slideSel.innerHTML = (deck.slides_outline || [])
      .map((s: AnyObj) => `<option value="${Number(s.index)}" ${s.index === curSlideIdx ? "selected" : ""}>${escHtml(s.code)} · ${escHtml(String(s.title || "").slice(0, 32))}${s.source_updated ? " · 源已更新" : ""}</option>`)
      .join("");

    $<HTMLButtonElement>("btnPrev").disabled = curSlideIdx <= 1;
    $<HTMLButtonElement>("btnNext").disabled = curSlideIdx >= deck.slide_count;

    $("slotBadge").textContent = `${curSourceLang.toUpperCase()} ⇄ ${curTargetLang.toUpperCase()} · ${slide.code}/${deck.slide_count}`;
    $("slotBadge").className = "badge ok";
    $("renderBadge").textContent = `渲染: ${deck.render_status}`;
    const lp = slide.lang_profile || {};
    const mCnt = (state.merged_languages || []).length;
    $("langDetectHint").textContent = `已合并 ${mCnt} 语种 · 检测: ${lp.detected_script || curSourceLang}`;

    $("rawTextBox").textContent = slide.raw_text || "（本页无文本）";
    syncEditorsForActiveLanguages(slideChanged ? blockPos : "keep");
    if (slideChanged) {
      showQuickWordCard(null as any);
      setActiveBlock(curBlockIdx, true);
    }

    renderVocab(state.vocab);
    if (slideChanged || !$<HTMLImageElement>("slideImg").src) {
      loadSlideImage(curDeckId, curSlideIdx);
    }
    if (!silent) {
      setStatus(`已加载 ${deck.deck_name} · ${slide.code}《${slide.title}》`, "ok");
    } else {
      setStatus(`🔄 已同步主智能体更新（${slide.code}）`, "ok");
    }
  } catch (err: any) {
    if (!silent) setStatus(`加载失败：${err.message}`, "err");
  }
}

function isUserTypingInEditor(): boolean {
  if (saveTimer !== null || saveInFlight || importInFlight || autosaveInFlight) return true;
  const ae = document.activeElement as HTMLElement | null;
  if (!ae) return false;
  const tag = (ae.tagName || "").toUpperCase();
  return tag === "TEXTAREA" || tag === "INPUT" || ae.isContentEditable === true;
}

function startAutoSyncPoller() {
  if (pollTimer !== null) return;
  const checkRev = async () => {
    if (document.visibilityState === "hidden" || isUserTypingInEditor()) return;
    try {
      const res = await callTool("app_poll_rev", { deck_id: curDeckId });
      if (res?.state_rev && lastStateRev && res.state_rev !== lastStateRev) {
        lastStateRev = res.state_rev;
        await loadBootstrap(curDeckId, curSlideIdx, true);
      } else if (res?.state_rev && !lastStateRev) {
        lastStateRev = res.state_rev;
      }
    } catch {}
  };
  pollTimer = window.setInterval(checkRev, 2500);
  window.addEventListener("focus", () => { checkRev(); });
}

function hidePptxUpdateToast() {
  const box = document.getElementById("pptxUpdateToast");
  if (box) box.classList.remove("open");
}

function showPptxUpdateToast(updateInfo: AnyObj, savedHint = "") {
  const box = document.getElementById("pptxUpdateToast");
  if (!box) return;
  pendingPptxUpdate = updateInfo;
  const sumEl = document.getElementById("pptxToastSummary");
  const metaEl = document.getElementById("pptxToastMeta");
  const yesBtn = document.getElementById("btnPptxToastYes") as HTMLButtonElement | null;
  if (sumEl) {
    sumEl.textContent = (updateInfo.summary || "检测到外部源 PPTX 已更新") + "，是否立即增量更新？";
  }
  if (metaEl) {
    metaEl.textContent =
      (savedHint || "已先自动保存稿件与陌生词库") + "；未改动页的润色稿与生词页码将自动保留。";
  }
  if (yesBtn) {
    yesBtn.disabled = false;
    yesBtn.textContent = "是，增量更新";
  }
  box.classList.add("open");
}

function collectCurrentEditorScripts(): AnyObj | null {
  if (!curDeckId || !state?.current_slide) return null;
  const enEl = document.getElementById("enEditor") as HTMLTextAreaElement | null;
  const zhEl = document.getElementById("zhEditor") as HTMLTextAreaElement | null;
  if (!enEl || !zhEl) return null;
  const pLang = getPrimaryLang();
  const cLang = getCompanionLang();
  return { [pLang]: enEl.value, [cLang]: zhEl.value };
}

async function runAutosaveAndCheckUpdate(trigger: "timer" | "manual", forceShowPrompt = false) {
  if (autosaveInFlight) return;
  autosaveInFlight = true;
  try {
    if (saveTimer !== null) {
      window.clearTimeout(saveTimer);
      saveTimer = null;
    }
    const scriptsMap = collectCurrentEditorScripts();
    const res = await callTool("app_autosave_and_check_update", {
      deck_id: curDeckId,
      slide_index: curSlideIdx,
      scripts_map: scriptsMap,
      source_lang: curSourceLang,
      target_lang: curTargetLang,
      reason: trigger === "timer" ? "timer_5min" : "manual_check",
    });
    if (res?.state_rev) lastStateRev = res.state_rev;

    const nowTime = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const upd = res?.pptx_update || {};
    const autoInfo = res?.autosave || {};
    const savedHint = `已自动保存稿件与陌生词库（${autoInfo.unfamiliar_count ?? 0} 词 · ${nowTime}）`;

    if (upd.changed) {
      const sha = String(upd.new_sha256 || "");
      if (forceShowPrompt || !sha || sha !== dismissedPptxSha) {
        showPptxUpdateToast(upd, savedHint);
      }
      if (trigger === "manual") {
        setStatus(`${savedHint} · 发现源 PPTX 更新，可在右下角确认更新`, "warn");
      }
    } else {
      hidePptxUpdateToast();
      if (trigger === "manual") {
        if (!curDeckId) {
          setStatus(`${savedHint}`, "ok");
        } else if (upd.available === false) {
          const missMsg = upd.reason === "source_missing" ? "源 PPTX 原路径不可访问" : "当前项目未绑定外部 PPTX 路径";
          setStatus(`${savedHint} · ${missMsg}`, "warn");
        } else {
          setStatus(`${savedHint} · 源 PPTX 无变动`, "ok");
        }
      } else if (!isUserTypingInEditor()) {
        setStatus(`⏱ ${savedHint}${curDeckId ? " · 源 PPTX 无变动" : ""}`, "ok");
      }
    }
  } catch (err: any) {
    if (trigger === "manual") {
      setStatus(`自动保存 / 检测 PPT 更新失败：${err?.message || err}`, "err");
    }
  } finally {
    autosaveInFlight = false;
  }
}

async function applyIncrementalPptxSync() {
  if (!curDeckId) return;
  const yesBtn = document.getElementById("btnPptxToastYes") as HTMLButtonElement | null;
  const noBtn = document.getElementById("btnPptxToastNo") as HTMLButtonElement | null;
  if (yesBtn) {
    yesBtn.disabled = true;
    yesBtn.textContent = "增量同步中...";
  }
  if (noBtn) noBtn.disabled = true;
  setStatus("正在备份并增量同步源 PPTX（保留已编辑讲稿与陌生词库）...");
  try {
    const res = await callTool("app_sync_pptx_deck", {
      deck_id: curDeckId,
      render_images: true,
    });
    if (res?.state_rev) lastStateRev = res.state_rev;
    dismissedPptxSha = "";
    pendingPptxUpdate = null;
    hidePptxUpdateToast();
    const targetSlide = Math.max(1, Math.min(curSlideIdx, Number(res.new_slide_count || 1)));
    await loadBootstrap(curDeckId, targetSlide, true, "keep");
    await loadSlideImage(curDeckId, targetSlide);
    const updCnt = (res.updated_slides || []).length;
    const addCnt = (res.added_slides || []).length;
    const remCnt = Number(res.removed_slide_count || 0);
    const vocabRemap = Number(res.remapped_vocab_refs || 0);
    setStatus(
      `✅ 已增量同步 PPTX（${res.old_slide_count}→${res.new_slide_count} 页 · 改动 ${updCnt} / 新增 ${addCnt} / 删减 ${remCnt} · 保留 ${res.preserved_scripts_count ?? 0} 页讲稿${vocabRemap ? ` · 校正 ${vocabRemap} 条生词页码` : ""}）`,
      "ok"
    );
  } catch (err: any) {
    if (yesBtn) {
      yesBtn.disabled = false;
      yesBtn.textContent = "是，增量更新";
    }
    setStatus(`增量同步 PPTX 失败：${err?.message || err}`, "err");
  } finally {
    if (noBtn) noBtn.disabled = false;
  }
}

function startAutosaveAndUpdateMonitor() {
  if (autosaveTimer !== null) return;
  autosaveTimer = window.setInterval(() => {
    runAutosaveAndCheckUpdate("timer", false);
  }, AUTOSAVE_INTERVAL_MS);
}

async function saveCurrentSlideScriptsNow(silent = false): Promise<void> {
  if (!curDeckId || !state?.current_slide) return;
  if (saveTimer !== null) {
    window.clearTimeout(saveTimer);
    saveTimer = null;
  }
  saveInFlight = true;
  try {
    const pLang = getPrimaryLang();
    const cLang = getCompanionLang();
    const pText = $<HTMLTextAreaElement>("enEditor").value;
    const cText = $<HTMLTextAreaElement>("zhEditor").value;
    const payload: AnyObj = {
      deck_id: curDeckId,
      slide_index: curSlideIdx,
      scripts_map: { [pLang]: pText, [cLang]: cText },
      source_lang: curSourceLang,
      target_lang: curTargetLang,
    };
    const res = await callTool("app_save_slide_scripts", payload);
    if (state?.current_slide?.scripts) {
      state.current_slide.scripts[pLang] = pText;
      state.current_slide.scripts[cLang] = cText;
    }
    if (res.state_rev) lastStateRev = res.state_rev;
    if (res.vocab) renderVocab(res.vocab);
    if (!silent) setStatus(`已自动保存 ${res.code}（${pLang}/${cLang}）讲稿修改`, "ok");
  } catch (err: any) {
    if (!silent) setStatus(`自动保存失败：${err.message}`, "err");
  } finally {
    saveInFlight = false;
  }
}

async function flushPendingScriptSave(): Promise<void> {
  if (saveTimer !== null) {
    await saveCurrentSlideScriptsNow(true);
  }
}

function scheduleSave() {
  if (!curDeckId) return;
  updateWordCounters();
  if (saveTimer !== null) window.clearTimeout(saveTimer);
  saveTimer = window.setTimeout(() => {
    saveTimer = null;
    saveCurrentSlideScriptsNow(false);
  }, 550);
}

function closeGuideModal() {
  const m = $("guideModal");
  if (!m) return;
  m.classList.remove("open");
  $("guideModalBody").innerHTML = "";
  $("guideModalFoot").innerHTML = "";
}

function flashBtnLabel(btn: HTMLElement | null, tempLabel: string, ms = 1800) {
  if (!btn) return;
  const orig = btn.dataset.origLabel || btn.textContent || "";
  btn.dataset.origLabel = orig;
  btn.textContent = tempLabel;
  window.setTimeout(() => {
    if (document.body.contains(btn)) btn.textContent = orig;
  }, ms);
}

async function copyTextReliably(text: string): Promise<{ ok: boolean; method: string }> {
  const val = String(text ?? "");
  if (!val) return { ok: false, method: "empty" };
  // Tier 1: Standard Clipboard API (may be blocked inside sandboxed MCP App iframes)
  try {
    if (window.isSecureContext && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(val);
      return { ok: true, method: "clipboard_api" };
    }
  } catch {}
  // Tier 2: Hidden readonly textarea + execCommand('copy')
  try {
    const ta = document.createElement("textarea");
    ta.value = val;
    ta.readOnly = true;
    ta.style.position = "fixed";
    ta.style.left = "0";
    ta.style.top = "0";
    ta.style.opacity = "0";
    ta.style.pointerEvents = "none";
    document.body.appendChild(ta);
    ta.focus({ preventScroll: true });
    ta.select();
    ta.setSelectionRange(0, val.length);
    const copied = Boolean(document.execCommand && document.execCommand("copy"));
    ta.remove();
    if (copied) return { ok: true, method: "exec_command" };
  } catch {}
  // Tier 3: Native OS clipboard via local app-only backend tool (works inside strict sandboxed iframes!)
  try {
    const res = await callTool("app_copy_to_clipboard", { text: val });
    if (res?.ok) return { ok: true, method: String(res.backend || "native_backend") };
  } catch {}
  return { ok: false, method: "none" };
}

async function copyCmdText(cmd: string, feedback?: string) {
  const cp = await copyTextReliably(cmd);
  if (cp.ok) {
    setStatus(feedback || `已复制命令：${cmd}`, "ok");
  } else {
    setStatus(`无法自动写入剪贴板，请手动复制：${cmd}`, "warn");
  }
}

function openSettingsDrawerForDiy(openAdv = true) {
  closeGuideModal();
  $("settingsDrawer").classList.add("open");
  if (openAdv) {
    $<HTMLInputElement>("chkAdvancedMode").checked = true;
    $("advancedConfigPanel").classList.add("open");
    $("advModeBadge").textContent = "高级 DIY 已开启";
    $("advModeBadge").className = "badge ok";
    callTool("app_configure_backend", { advanced_mode: true }).catch(() => {});
  }
  $("settingsDrawer").scrollIntoView?.({ behavior: "smooth", block: "nearest" });
}

function openImportGuideModal(actionName = "当前操作") {
  $("guideModalTitle").textContent = "📥 尚未导入演示文稿";
  $("guideModalBody").innerHTML = `
    <div class="guide-summary">执行「${escHtml(actionName)}」前请先加载一份 <code>.pptx</code>（只读硬解析，不修改原文件）。</div>
    <div class="guide-opt ready">
      <div class="guide-opt-head"><span class="guide-opt-title">粘贴本地 .pptx 路径</span><span class="badge ok">推荐</span></div>
      <div class="row">
        <input id="gmPptxPath" type="text" class="grow" placeholder="例如 /path/to/presentation.pptx 或 C:\\...\\presentation.pptx" />
        <button id="gmBtnImportPath" type="button" class="primary">硬解析导入</button>
      </div>
    </div>
    <div class="guide-opt">
      <div class="guide-opt-head"><span class="guide-opt-title">或直接选择本地文件</span></div>
      <div class="row">
        <input id="gmPptxFile" type="file" accept=".pptx" />
      </div>
    </div>
  `;
  $("guideModalFoot").innerHTML = `
    <span class="v-meta">也可让主智能体调用 <code>import_pptx</code></span>
    <button id="gmBtnCancel" type="button">取消</button>
  `;
  $("guideModal").classList.add("open");
  $("gmBtnCancel").onclick = closeGuideModal;
  $("gmBtnImportPath").onclick = async () => {
    const p = $<HTMLInputElement>("gmPptxPath").value.trim();
    if (!p) return setStatus("请输入 .pptx 绝对路径", "warn");
    closeGuideModal();
    setStatus("正在硬解析 PPTX 并渲染预览图...");
    try {
      const res = await callTool("app_import_pptx", { file_path: p, render_images: true });
      await loadBootstrap(res.deck_id, 1);
      if (res.render_status === "not_available") openRendererGuideModal();
    } catch (err: any) {
      setStatus(`导入失败：${err.message}`, "err");
    }
  };
  $("gmPptxFile").onchange = (ev) => {
    const file = (ev.target as HTMLInputElement).files?.[0];
    if (!file) return;
    closeGuideModal();
    setStatus(`正在读取并硬解析 ${file.name}...`);
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const b64 = String(reader.result || "").split(",")[1] || "";
        const res = await callTool("app_upload_pptx_base64", { filename: file.name, data_base64: b64, render_images: true });
        await loadBootstrap(res.deck_id, 1);
        if (res.render_status === "not_available") openRendererGuideModal();
      } catch (err: any) {
        setStatus(`文件导入失败：${err.message}`, "err");
      }
    };
    reader.readAsDataURL(file);
  };
}

function renderGuidanceOptionsModal(
  guidance: AnyObj,
  handlers: {
    onOption: (opt: AnyObj, rememberOsFallback: boolean) => Promise<void>;
    onRetry: () => Promise<void>;
    onOpenConfig?: () => void;
  }
) {
  $("guideModalTitle").textContent = guidance.title || "引擎引导";
  const opts: AnyObj[] = guidance.options || [];
  const optsHtml = opts
    .map((o, idx) => {
      const isPrimary = o.badge_cls === "ok" && o.action_type !== "install_guide";
      return `
      <div class="guide-opt ${o.badge_cls === "ok" ? "ready" : ""}">
        <div class="guide-opt-head">
          <span class="guide-opt-title">${escHtml(o.title)} <span class="badge ${escHtml(o.badge_cls || "")}">${escHtml(o.badge || "")}</span></span>
          <button type="button" class="gm-opt-btn ${isPrimary ? "primary" : ""}" data-oidx="${idx}">${escHtml(o.action_label || "选择")}</button>
        </div>
        ${o.detail ? `<div class="v-meta">${escHtml(o.detail)}</div>` : ""}
        ${
          o.command
            ? `<div class="guide-cmd"><code>${escHtml(o.command)}</code><button type="button" class="gm-copy-cmd" data-cmd="${escHtml(o.command)}" style="padding:2px 6px;font-size:11px;">📋</button></div>`
            : ""
        }
      </div>`;
    })
    .join("");

  const remHtml = guidance.show_remember_os_fallback
    ? `<label class="v-meta" style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;">
         <input type="checkbox" id="gmChkRememberOs" /> 以后无热语音模型时直接用系统语音兜底，不再弹窗
       </label>`
    : "";

  $("guideModalBody").innerHTML = `
    <div class="guide-summary">${escHtml(guidance.summary || "")}</div>
    ${optsHtml}
    ${remHtml}
  `;
  $("guideModalFoot").innerHTML = `
    <div class="row">
      <button id="gmBtnRetry" type="button">↻ 重新检测</button>
      <button id="gmBtnOpenCfg" type="button">⚙️ 配置 / DIY</button>
    </div>
    <button id="gmBtnCancel" type="button">取消</button>
  `;
  $("guideModal").classList.add("open");

  $("gmBtnCancel").onclick = closeGuideModal;
  $("gmBtnOpenCfg").onclick = () => (handlers.onOpenConfig ? handlers.onOpenConfig() : openSettingsDrawerForDiy(guidance.kind === "tts"));
  $("gmBtnRetry").onclick = async () => {
    const b = $<HTMLButtonElement>("gmBtnRetry");
    b.disabled = true;
    b.textContent = "检测中...";
    try {
      await handlers.onRetry();
    } finally {
      if (document.body.contains(b)) {
        b.disabled = false;
        b.textContent = "↻ 重新检测";
      }
    }
  };
  $("guideModalBody").querySelectorAll<HTMLButtonElement>(".gm-copy-cmd").forEach((btn) => {
    btn.onclick = () => copyCmdText(btn.dataset.cmd || "", "已复制命令，完成后点「↻ 重新检测」");
  });
  $("guideModalBody").querySelectorAll<HTMLButtonElement>(".gm-opt-btn").forEach((btn) => {
    btn.onclick = async () => {
      const idx = parseInt(btn.dataset.oidx || "0", 10);
      const opt = opts[idx];
      if (!opt) return;
      const rem = Boolean(($("gmChkRememberOs") as HTMLInputElement | null)?.checked);
      await handlers.onOption(opt, rem);
    };
  });
}

async function openRendererGuideModal() {
  try {
    const pf = await callTool("app_preflight_check", { action: "render_preview" });
    if (!pf.needs_guidance) {
      setStatus("预览图渲染组件已就绪，请重新导入 PPTX 生成预览图", "ok");
      return;
    }
    renderGuidanceOptionsModal(pf.guidance, {
      onOption: async (opt) => {
        if (opt.command) await copyCmdText(opt.command, "已复制安装命令，安装后点「↻ 重新检测」");
      },
      onRetry: async () => {
        const again = await callTool("app_preflight_check", { action: "render_preview" });
        if (!again.needs_guidance) {
          closeGuideModal();
          setStatus("✅ 已检测到预览图渲染组件，重新导入 PPTX 即可生成预览图", "ok");
        } else {
          setStatus("仍未检出 LibreOffice / PowerPoint COM", "warn");
        }
      },
    });
  } catch (err: any) {
    setStatus(`检测渲染组件失败：${err.message}`, "err");
  }
}

async function openPluginHubModal() {
  $("guideModalTitle").textContent = "🧩 插件与热模型能力中心";
  $("guideModalBody").innerHTML = `<div class="v-meta">正在探测 5 类插件与热模型状态...</div>`;
  $("guideModalFoot").innerHTML = `<button id="gmBtnCancel" type="button">关闭</button>`;
  $("guideModal").classList.add("open");
  $("gmBtnCancel").onclick = closeGuideModal;

  try {
    const hub = await callTool("app_get_plugin_hub", { probe_translation: true });
    const slots: AnyObj[] = hub.slots || [];
    const uiPrefs = hub.ui_preferences || {};

    const slotsHtml = slots
      .map((s) => {
        const rows = (s.items || [])
          .map((it: AnyObj) => {
            const isCur = s.active === it.id;
            let btnHtml = "";
            if (s.slot === "tts") {
              btnHtml = it.available
                ? `<button type="button" class="ph-switch-tts ${isCur ? "primary" : ""}" data-id="${escHtml(it.id)}">${isCur ? "当前使用" : "切换"}</button>`
                : it.install_cmd
                ? `<button type="button" class="gm-copy-cmd" data-cmd="${escHtml(it.install_cmd)}">📋 命令</button>`
                : `<button type="button" class="ph-open-diy">⚙️ 配置</button>`;
            } else if (s.slot === "translation") {
              if (it.id === "agent_direct") {
                btnHtml = `<button type="button" class="ph-agent-polish">✨ 润色本页</button>`;
              } else {
                btnHtml = `<button type="button" class="ph-switch-card ${it.active ? "primary" : ""}" data-id="${escHtml(it.id)}">${it.active ? "当前卡" : "切换"}</button>`;
              }
            } else if (s.slot === "calibration") {
              btnHtml = it.available
                ? `<button type="button" class="ph-switch-cal ${isCur ? "primary" : ""}" data-id="${escHtml(it.id)}">${isCur ? "当前" : "启用"}</button>`
                : it.install_cmd
                ? `<button type="button" class="gm-copy-cmd" data-cmd="${escHtml(it.install_cmd)}">📋 安装</button>`
                : "";
            } else if (it.install_cmd) {
              btnHtml = `<button type="button" class="gm-copy-cmd" data-cmd="${escHtml(it.install_cmd)}">📋 安装</button>`;
            }
            return `
            <div class="slot-row">
              <span><strong>${escHtml(it.name)}</strong> <span class="badge ${escHtml(it.badge_cls || "")}">${escHtml(it.status_label || "")}</span></span>
              <span>${btnHtml}</span>
            </div>`;
          })
          .join("");
        const extraAutoBtn =
          s.slot === "tts"
            ? `<button type="button" class="ph-switch-tts ${s.active === "auto" ? "primary" : ""}" data-id="auto" style="padding:2px 6px;font-size:11px;">auto 自动降级</button>`
            : s.slot === "calibration"
            ? `<button type="button" class="ph-switch-cal ${s.active === "auto" ? "primary" : ""}" data-id="auto" style="padding:2px 6px;font-size:11px;">auto 自动选择</button>`
            : "";
        return `
        <div class="slot-sec">
          <div class="guide-opt-head">
            <span class="guide-opt-title">${escHtml(s.title)}</span>
            <span class="row">${extraAutoBtn}<span class="v-meta">当前: ${escHtml(s.active)}</span></span>
          </div>
          ${rows}
        </div>`;
      })
      .join("");

    const extPlugins: AnyObj[] = hub.external_plugins || [];
    const extHtml = extPlugins.length
      ? `<div class="slot-sec"><div class="guide-opt-title">🔌 已发现外部扩展 (${extPlugins.length})</div>${extPlugins
          .map((ep) => `<div class="slot-row"><span><strong>${escHtml(ep.name)}</strong> (${escHtml(ep.slot)})</span><span class="badge ok">v${escHtml(ep.version)}</span></div>`)
          .join("")}</div>`
      : "";

    $("guideModalBody").innerHTML = `
      ${slotsHtml}
      ${extHtml}
      <div class="slot-sec">
        <div class="guide-opt-title">🧭 引导偏好</div>
        <label class="v-meta" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
          <input type="checkbox" id="phChkGuideMissing" ${uiPrefs.guide_on_missing_hot_model !== false ? "checked" : ""} /> 缺少热模型时弹出引导选择框
        </label>
        <label class="v-meta" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
          <input type="checkbox" id="phChkSilentOs" ${uiPrefs.allow_silent_os_tts_fallback ? "checked" : ""} /> 无神经语音时静默降级系统语音
        </label>
      </div>
    `;
    $("guideModalFoot").innerHTML = `
      <div class="row">
        <button id="phBtnRefresh" type="button">↻ 刷新探测</button>
        <button id="phBtnOpenDiy" type="button">⚙️ 高级 DIY</button>
      </div>
      <button id="gmBtnCancel" type="button">关闭</button>
    `;
    $("gmBtnCancel").onclick = closeGuideModal;
    $("phBtnRefresh").onclick = () => openPluginHubModal();
    $("phBtnOpenDiy").onclick = () => openSettingsDrawerForDiy(true);

    $("guideModalBody").querySelectorAll<HTMLButtonElement>(".gm-copy-cmd").forEach((b) => {
      b.onclick = () => copyCmdText(b.dataset.cmd || "");
    });
    $("guideModalBody").querySelectorAll<HTMLButtonElement>(".ph-open-diy").forEach((b) => {
      b.onclick = () => openSettingsDrawerForDiy(true);
    });
    $("guideModalBody").querySelectorAll<HTMLButtonElement>(".ph-agent-polish").forEach((b) => {
      b.onclick = () => {
        closeGuideModal();
        triggerDeepPolish();
      };
    });
    $("guideModalBody").querySelectorAll<HTMLButtonElement>(".ph-switch-tts").forEach((b) => {
      b.onclick = async () => {
        const pid = b.dataset.id || "auto";
        const r = await callTool("app_configure_backend", { tts_provider: pid });
        if (r.state_rev) lastStateRev = r.state_rev;
        const ts = await callTool("app_tts_status");
        renderTtsBadge(ts);
        if (state?.config?.tts_defaults) state.config.tts_defaults.provider = pid;
        setStatus(`已切换语音插件：${pid}`, "ok");
        openPluginHubModal();
      };
    });
    $("guideModalBody").querySelectorAll<HTMLButtonElement>(".ph-switch-card").forEach((b) => {
      b.onclick = async () => {
        const cid = b.dataset.id || "";
        await callTool("app_switch_model_card", { card_id: cid });
        await loadBootstrap(curDeckId, curSlideIdx, true, "keep");
        setStatus(`已切换翻译模型卡：${cid}`, "ok");
        openPluginHubModal();
      };
    });
    $("guideModalBody").querySelectorAll<HTMLButtonElement>(".ph-switch-cal").forEach((b) => {
      b.onclick = async () => {
        const cid = b.dataset.id || "auto";
        const r = await callTool("app_configure_backend", { calibration_backend: cid });
        if (r.state_rev) lastStateRev = r.state_rev;
        const ts = await callTool("app_tts_status");
        renderTtsBadge(ts);
        setStatus(`已切换音频校正插件：${cid}`, "ok");
        openPluginHubModal();
      };
    });
    const savePrefs = async () => {
      const g = $<HTMLInputElement>("phChkGuideMissing").checked;
      const s = $<HTMLInputElement>("phChkSilentOs").checked;
      const r = await callTool("app_configure_backend", {
        guide_on_missing_hot_model: g,
        allow_silent_os_tts_fallback: s,
      });
      if (r.state_rev) lastStateRev = r.state_rev;
      if (state?.config) state.config.ui_preferences = { guide_on_missing_hot_model: g, allow_silent_os_tts_fallback: s };
      setStatus("已更新引导偏好", "ok");
    };
    $("phChkGuideMissing").onchange = savePrefs;
    $("phChkSilentOs").onchange = savePrefs;
  } catch (err: any) {
    $("guideModalBody").innerHTML = `<div class="status-line err">探测失败：${escHtml(err.message)}</div>`;
  }
}

async function synthesizeText(
  text: string,
  langCode: string,
  label: string,
  opts?: { skipPreflight?: boolean; providerOverride?: string; autoStart?: boolean }
) {
  const clean = (text || "").trim();
  if (!clean) {
    setStatus("当前无文本可朗读", "warn");
    return;
  }
  if (!opts?.skipPreflight) {
    try {
      const pf = await callTool("app_preflight_check", { action: "tts_speak", lang_code: langCode });
      if (pf?.needs_guidance && pf.guidance) {
        renderGuidanceOptionsModal(pf.guidance, {
          onOption: async (opt, rememberOsFallback) => {
            if (opt.action_type === "use_once_or_switch") {
              if (rememberOsFallback) {
                const r = await callTool("app_configure_backend", { allow_silent_os_tts_fallback: true });
                if (r.state_rev) lastStateRev = r.state_rev;
                if (state?.config?.ui_preferences) state.config.ui_preferences.allow_silent_os_tts_fallback = true;
              }
              closeGuideModal();
              await synthesizeText(clean, langCode, label, { skipPreflight: true, providerOverride: opt.provider_id });
            } else if (opt.action_type === "switch_and_retry") {
              const r = await callTool("app_configure_backend", { tts_provider: opt.provider_id });
              if (r.state_rev) lastStateRev = r.state_rev;
              if (state?.config?.tts_defaults) state.config.tts_defaults.provider = opt.provider_id;
              closeGuideModal();
              await synthesizeText(clean, langCode, label, { skipPreflight: true, providerOverride: opt.provider_id });
            } else if (opt.action_type === "spawn_and_retry") {
              closeGuideModal();
              setStatus("🚀 正在拉起本地 Qwen3-TTS 并热加载模型（首次约 10–25s）...");
              await synthesizeText(clean, langCode, label, { skipPreflight: true, providerOverride: "qwen3_local", autoStart: true });
            } else if (opt.action_type === "install_guide" && opt.command) {
              await copyCmdText(opt.command, "已复制安装命令，安装后点「↻ 重新检测」");
            } else {
              openSettingsDrawerForDiy(true);
            }
          },
          onRetry: async () => {
            const again = await callTool("app_preflight_check", { action: "tts_speak", lang_code: langCode });
            if (!again.needs_guidance) {
              closeGuideModal();
              await synthesizeText(clean, langCode, label, { skipPreflight: true });
            } else {
              renderGuidanceOptionsModal(again.guidance, {
                onOption: async (opt, rem) => {
                  if (opt.action_type === "use_once_or_switch") {
                    if (rem) await callTool("app_configure_backend", { allow_silent_os_tts_fallback: true });
                    closeGuideModal();
                    await synthesizeText(clean, langCode, label, { skipPreflight: true, providerOverride: opt.provider_id });
                  } else if (opt.action_type === "switch_and_retry") {
                    await callTool("app_configure_backend", { tts_provider: opt.provider_id });
                    closeGuideModal();
                    await synthesizeText(clean, langCode, label, { skipPreflight: true, providerOverride: opt.provider_id });
                  } else if (opt.action_type === "install_guide" && opt.command) {
                    await copyCmdText(opt.command);
                  } else {
                    openSettingsDrawerForDiy(true);
                  }
                },
                onRetry: async () => {
                  closeGuideModal();
                  await synthesizeText(clean, langCode, label);
                },
              });
              setStatus("热语音模型仍未就绪，可切换可用引擎", "warn");
            }
          },
          onOpenConfig: () => openSettingsDrawerForDiy(true),
        });
        return;
      }
    } catch {}
  }

  const speaker = $<HTMLSelectElement>("ttsSpeakerSelect").value || "Aiden";
  const wpm = parseFloat($<HTMLSelectElement>("ttsWpmSelect").value) || 125;
  const provHint = opts?.providerOverride || state?.config?.tts_defaults?.provider || "auto";
  setStatus(`正在合成「${label}」（${provHint} · ${langCode}）...`);
  try {
    const payload: AnyObj = {
      text: clean,
      lang_code: langCode,
      speaker,
      target_wpm: wpm,
      slide_code: label,
    };
    if (opts?.providerOverride) payload.provider = opts.providerOverride;
    if (opts?.autoStart) payload.auto_start = true;
    const res = await callTool("app_tts_synthesize", payload);
    if (!res.ok) {
      setStatus(`TTS 未合成：${res.detail || res.error}`, "warn");
      return;
    }
    if (res.audio_base64) {
      playBase64Audio(res.audio_base64, res.mime_type || "audio/mpeg", true);
      const provUsed = res.provider_used || "tts";
      const fbTag = res.fallback_used ? " · 降级" : "";
      const calTag = res.calibration_backend_used && res.calibration_backend_used !== "cache" ? ` · ${res.calibration_backend_used}` : "";
      const wpmTag = res.actual_wpm ? ` · ${res.actual_wpm} WPM` : "";
      setStatus(
        `🔊 就绪（${res.cache_hit ? "缓存秒播" : provUsed}${fbTag}${calTag}${wpmTag} · ${Math.round((res.size_bytes || 0) / 1024)} KB）`,
        "ok"
      );
    } else {
      setStatus(`音频已缓存至 ${res.audio_path}（超过单次内联上限，请划选单句点读）`, "warn");
    }
    const ts = await callTool("app_tts_status");
    renderTtsBadge(ts);
  } catch (err: any) {
    setStatus(`TTS 合成失败：${err.message}`, "err");
  }
}

async function triggerLocalTranslate(opts?: { skipPreflight?: boolean }) {
  if (!curDeckId) {
    openImportGuideModal("本地模型生成");
    return;
  }
  const src = curSourceLang;
  const tgt = curTargetLang;
  const mode = $<HTMLSelectElement>("transModeSelect").value;
  if (!opts?.skipPreflight) {
    setStatus("正在检测翻译热模型状态...");
    try {
      const pf = await callTool("app_preflight_check", {
        action: "translate_slide",
        card_id: state?.active_model_card?.id || "",
      });
      if (pf?.needs_guidance && pf.guidance) {
        setStatus("翻译热模型未就绪，请在弹窗选择方案", "warn");
        renderGuidanceOptionsModal(pf.guidance, {
          onOption: async (opt) => {
            if (opt.action_type === "bind_model_and_retry") {
              await callTool("app_configure_provider", {
                card_id: opt.card_id || state?.active_model_card?.id,
                model_id: opt.model_id,
                activate: true,
              });
              closeGuideModal();
              await loadBootstrap(curDeckId, curSlideIdx, true, "keep");
              await triggerLocalTranslate({ skipPreflight: true });
            } else if (opt.action_type === "fallback_to_agent") {
              closeGuideModal();
              await triggerDeepPolish();
            } else if (opt.action_type === "switch_card_and_retry") {
              await callTool("app_switch_model_card", { card_id: opt.card_id });
              closeGuideModal();
              await loadBootstrap(curDeckId, curSlideIdx, true, "keep");
              await triggerLocalTranslate();
            } else if (opt.action_type === "install_guide" && opt.command) {
              await copyCmdText(opt.command, "已复制环境变量命令，设置后点「↻ 重新检测」");
            } else {
              openSettingsDrawerForDiy(false);
            }
          },
          onRetry: async () => {
            const again = await callTool("app_preflight_check", {
              action: "translate_slide",
              card_id: state?.active_model_card?.id || "",
            });
            if (!again.needs_guidance) {
              closeGuideModal();
              await triggerLocalTranslate({ skipPreflight: true });
            } else {
              setStatus("翻译热模型仍未就绪", "warn");
            }
          },
          onOpenConfig: () => openSettingsDrawerForDiy(false),
        });
        return;
      }
    } catch {}
  }

  setStatus(`正在调用模型卡 (${state?.active_model_card?.id}) 生成 ${src} → ${tgt}...`);
  try {
    const res = await callTool("app_translate_slide", {
      deck_id: curDeckId,
      slide_index: curSlideIdx,
      source_lang: src,
      target_lang: tgt,
      mode,
    });
    await loadBootstrap(curDeckId, curSlideIdx, false, "keep");
    setStatus(`生成完成（${res.model_used} · 术语 ${res.glossary_injected || 0} 条）`, "ok");
  } catch (err: any) {
    setStatus(`${err.message}`, "warn");
  }
}

async function triggerDeepPolish() {
  if (!curDeckId) {
    openImportGuideModal("深度润色本页");
    return;
  }
  const imgR = parseInt($<HTMLInputElement>("polishImgRad").value, 10);
  const txtR = parseInt($<HTMLInputElement>("polishTxtRad").value, 10);
  const wpm = parseFloat($<HTMLSelectElement>("ttsWpmSelect").value) || 125;
  setStatus(`正在打包前后 ±${imgR} 页图像与 ±${txtR} 页文字上下文...`);
  try {
    const pkt = await callTool("app_build_polish_packet", {
      deck_id: curDeckId,
      slide_index: curSlideIdx,
      img_radius: isNaN(imgR) ? 1 : imgR,
      text_radius: isNaN(txtR) ? 5 : txtR,
      target_wpm: wpm,
    });
    const promptText = pkt.agent_prompt || "";

    // 1. Native MCP App messaging (Antigravity / ZCode / Codex side pane)
    if (transportMode === "mcp" && mcpApp) {
      const caps = mcpApp.getHostCapabilities() as AnyObj | undefined;
      if (caps?.updateModelContext) {
        try {
          await mcpApp.updateModelContext({
            content: [{ type: "text", text: `Polish Context Packet: ${pkt.packet_path}\nSlides: P${pkt.window.text_range[0]}..P${pkt.window.text_range[1]}` }],
          });
        } catch {}
      }
      if (caps?.message) {
        await mcpApp.sendMessage({
          role: "user",
          content: [{ type: "text", text: promptText }],
        });
        setStatus(`已向当前对话智能体发送深度润色请求（含 ±${pkt.window.img_radius} 页图像 + ±${pkt.window.text_range[1] - curSlideIdx} 页上下文），完成后将自动回写本页。`, "ok");
        return;
      }
    }

    // 2. DSH NEXT / Browser bridge: emit postMessage to parent host + copy to clipboard
    try {
      window.parent?.postMessage({ type: "prepare-for-speech:polish", packet: pkt, prompt: promptText }, "*");
    } catch {}
    const cpPolish = await copyTextReliably(promptText);
    if (cpPolish.ok) {
      setStatus(`润色上下文包已生成 (${pkt.packet_path})，完整调度指令已复制至剪贴板，粘贴给对话智能体即可自动回写！`, "ok");
    } else {
      setStatus(`润色上下文包已生成：${pkt.packet_path}`, "warn");
    }
  } catch (err: any) {
    setStatus(`构建润色上下文失败：${err.message}`, "err");
  }
}

function wireEvents() {
  $("btnToggleImport").onclick = () => {
    $("importDrawer").classList.toggle("open");
    $("exportDrawer").classList.remove("open");
  };
  $("btnCloseImport").onclick = () => $("importDrawer").classList.remove("open");
  $("btnToggleExport").onclick = () => {
    $("exportDrawer").classList.toggle("open");
    $("importDrawer").classList.remove("open");
  };
  $("btnCloseExport").onclick = () => $("exportDrawer").classList.remove("open");
  $("btnTogglePlugins").onclick = () => openPluginHubModal();
  $("ttsBadge").onclick = () => openPluginHubModal();
  $("btnGuideClose").onclick = closeGuideModal;
  $("guideModal").onclick = (ev) => {
    if (ev.target === $("guideModal")) closeGuideModal();
  };
  $("btnToggleSettings").onclick = () => $("settingsDrawer").classList.toggle("open");
  $("btnCloseSettings").onclick = () => $("settingsDrawer").classList.remove("open");
  const themeBtn = document.getElementById("btnThemeToggle");
  if (themeBtn) {
    themeBtn.onclick = () => {
      const cur = document.documentElement.dataset.theme;
      const prefersDark = window.matchMedia?.("(prefers-color-scheme: dark)")?.matches;
      const next = cur ? (cur === "dark" ? "light" : "dark") : (prefersDark ? "light" : "dark");
      document.documentElement.dataset.theme = next;
    };
  }
  $("btnSyncPptx").onclick = () => {
    if (!curDeckId) {
      openImportGuideModal("检测源 PPTX 更新");
      return;
    }
    runAutosaveAndCheckUpdate("manual", true);
  };
  $("btnPptxToastYes").onclick = () => applyIncrementalPptxSync();
  $("btnPptxToastNo").onclick = () => {
    dismissedPptxSha = String(pendingPptxUpdate?.new_sha256 || "");
    hidePptxUpdateToast();
    setStatus("已暂缓更新，稿件与陌生词库已先自动保存；随时可点「检测 PPT」或 ↻ 手动更新。", "ok");
  };
  $("btnRefresh").onclick = async () => {
    await loadBootstrap(curDeckId, curSlideIdx, false, "keep");
    if (curDeckId) {
      await runAutosaveAndCheckUpdate("manual", true);
    }
  };

  $("pdfModeSelect").onchange = () => {
    $("pdfCompanionWrap").style.display = $<HTMLSelectElement>("pdfModeSelect").value === "bilingual_handout" ? "inline-flex" : "none";
  };
  $("pdfPrimaryLangSelect").onchange = () => { pdfLangManualOverride = true; };
  $("pdfCompanionLangSelect").onchange = () => { pdfLangManualOverride = true; };
  $("btnSwapPdfLangs").onclick = () => {
    const pSel = $<HTMLSelectElement>("pdfPrimaryLangSelect");
    const cSel = $<HTMLSelectElement>("pdfCompanionLangSelect");
    const tmp = pSel.value;
    pSel.value = cSel.value;
    cSel.value = tmp;
    pdfLangManualOverride = true;
  };

  $("btnDoExportPdf").onclick = async () => {
    if (!curDeckId) {
      openImportGuideModal("导出打印稿 PDF");
      return;
    }
    const mode = $<HTMLSelectElement>("pdfModeSelect").value;
    const primaryLang = $<HTMLSelectElement>("pdfPrimaryLangSelect").value || "";
    const companionLang = $<HTMLSelectElement>("pdfCompanionLangSelect").value || "";
    const autoTrans = $<HTMLInputElement>("chkPdfAutoTrans").checked;
    const modeLabel =
      mode === "single_lang"
        ? `单语打印稿 (${primaryLang} · _____ PAGE _____)`
        : `分页双语对照练习稿 (${primaryLang} ⇄ ${companionLang})`;
    setStatus(`正在生成 ${modeLabel} PDF${autoTrans ? "（含缺失页自动翻译补全）" : ""}...`);
    const box = $("pdfResultBox");
    box.classList.remove("open");
    try {
      const res = await callTool("app_export_pdf", {
        deck_id: curDeckId,
        mode,
        primary_lang: primaryLang,
        companion_lang: companionLang,
        slide_range: $<HTMLInputElement>("pdfSlideRange").value.trim(),
        output_path: $<HTMLInputElement>("pdfOutputPath").value.trim(),
        target_wpm: parseFloat($<HTMLSelectElement>("ttsWpmSelect").value) || 125,
        include_unfamiliar: $<HTMLInputElement>("chkPdfUnfamiliar").checked,
        include_advanced_vocab: $<HTMLInputElement>("chkPdfAdvVocab").checked,
        highlight_math: $<HTMLInputElement>("chkPdfMath").checked,
        include_vocab_appendix: $<HTMLInputElement>("chkPdfAppendix").checked,
        auto_translate_missing: autoTrans,
        translate_mode: $<HTMLSelectElement>("transModeSelect").value || "draft_speech",
        return_base64: true,
      });
      if (!res.ok) {
        setStatus(`导出 PDF 未完成：${res.detail || res.error}`, "warn");
        return;
      }
      const kb = Math.round((res.size_bytes || 0) / 1024);
      const st = res.stats || {};
      const pl = res.primary_lang?.name_zh ? `${res.primary_lang.name_zh}(${res.primary_lang.code})` : primaryLang;
      const cl = res.companion_lang?.name_zh ? ` ⇄ ${res.companion_lang.name_zh}(${res.companion_lang.code})` : "";
      const autoNote = res.auto_translated_count ? ` · 自动翻译补全 ${res.auto_translated_count} 页` : "";
      const missArr = [...(res.missing_primary_slides || []), ...(res.missing_companion_slides || [])];
      const warnHtml =
        (res.auto_translate_errors?.length
          ? `<div class="v-meta" style="color:var(--warn);">⚠️ 自动翻译提醒：${escHtml(res.auto_translate_errors[0].error)}</div>`
          : "") +
        (missArr.length
          ? `<div class="v-meta" style="color:var(--warn);">ℹ️ 以下页尚无所选语种讲稿：${escHtml(Array.from(new Set(missArr)).slice(0, 10).join(", "))}（可勾选自动翻译补全或让主智能体植入）</div>`
          : "");
      box.innerHTML = `
        <div><strong>✅ PDF 导出成功</strong>（${escHtml(pl + cl)} · ${res.page_count} 页 · ${kb} KB · 粗体词汇 ${st.bold_vocab_hits ?? 0} 处 · 数学/参数底纹 ${st.math_unit_hits ?? 0} 处${escHtml(autoNote)}）</div>
        ${warnHtml}
        <input type="text" id="pdfPathDisplay" class="mono" readonly value="${escHtml(res.pdf_path)}" style="width:100%;font-size:11px;padding:4px 8px;" title="点击自动全选路径" />
        <div class="row">
          <button type="button" id="btnCopyPdfPath">📋 复制 PDF 路径</button>
          <button type="button" id="btnCopyPdfFile" title="复制 PDF 文件本体到剪贴板，可直接 Ctrl+V 粘贴到微信或文件夹">📄 复制 PDF 文件</button>
          <button type="button" id="btnRevealPdf" title="在系统文件管理器中定位该 PDF">📂 打开文件夹</button>
          ${res.pdf_base64 ? `<button type="button" id="btnDownloadPdf" class="primary">⬇️ 下载 PDF</button>` : `<span class="v-meta">（文件较大已直接落盘至上述路径）</span>`}
        </div>
      `;
      box.classList.add("open");
      const pathInput = document.getElementById("pdfPathDisplay") as HTMLInputElement | null;
      if (pathInput) {
        pathInput.onclick = () => {
          pathInput.focus();
          pathInput.select();
        };
      }
      $("btnCopyPdfPath").onclick = async () => {
        const btn = $("btnCopyPdfPath");
        const cp = await copyTextReliably(res.pdf_path || "");
        if (cp.ok) {
          flashBtnLabel(btn, "✅ 已复制路径");
          setStatus(`已复制 PDF 本地路径（${cp.method}）。`, "ok");
        } else {
          if (pathInput) {
            pathInput.focus();
            pathInput.select();
          }
          setStatus("自动复制受限，已全选上方路径，请按 Ctrl+C 复制。", "warn");
        }
      };
      $("btnCopyPdfFile").onclick = async () => {
        const btn = $("btnCopyPdfFile");
        try {
          const r = await callTool("app_copy_to_clipboard", { file_path: res.pdf_path || "" });
          if (r?.ok) {
            flashBtnLabel(btn, "✅ 已复制文件");
            setStatus("已复制 PDF 文件到系统剪贴板，可直接 Ctrl+V 粘贴到微信或文件夹。", "ok");
          } else {
            setStatus(`复制 PDF 文件未就绪：${r?.detail || r?.error || "不支持"}`, "warn");
          }
        } catch (err: any) {
          setStatus(`复制 PDF 文件失败：${err?.message || err}`, "err");
        }
      };
      $("btnRevealPdf").onclick = async () => {
        try {
          const r = await callTool("app_reveal_export_file", { file_path: res.pdf_path || "" });
          if (r?.ok) {
            setStatus("已在文件管理器中定位导出的 PDF。", "ok");
          } else {
            setStatus(`打开文件夹不可用：${r?.error || "not_available"}`, "warn");
          }
        } catch (err: any) {
          setStatus(`打开文件夹失败：${err?.message || err}`, "err");
        }
      };
      if (res.pdf_base64) {
        const triggerDl = () => {
          const bin = atob(res.pdf_base64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          const blob = new Blob([bytes], { type: "application/pdf" });
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = res.filename || `${curDeckId}_${mode}.pdf`;
          a.rel = "noopener";
          document.body.appendChild(a);
          a.click();
          a.remove();
          window.setTimeout(() => URL.revokeObjectURL(url), 4000);
        };
        $("btnDownloadPdf").onclick = triggerDl;
      }
      if (res.auto_translated_count > 0) await loadBootstrap(curDeckId, curSlideIdx, true, "keep");
      setStatus(`已生成 ${modeLabel} PDF（${res.page_count} 页）→ ${res.pdf_path}`, "ok");
    } catch (err: any) {
      setStatus(`导出打印稿 PDF 失败：${err.message}`, "err");
    }
  };

  $("deckSelect").onchange = async () => {
    await flushPendingScriptSave();
    const did = $<HTMLSelectElement>("deckSelect").value;
    dismissedPptxSha = "";
    pendingPptxUpdate = null;
    hidePptxUpdateToast();
    callTool("app_configure_backend", { active_deck_id: did }).catch(() => {});
    loadBootstrap(did, 1, false, "first");
  };
  $("slideSelect").onchange = async () => {
    const nextIdx = parseInt($<HTMLSelectElement>("slideSelect").value, 10);
    await flushPendingScriptSave();
    loadBootstrap(curDeckId, nextIdx, false, "first");
  };
  $("btnPrev").onclick = async () => {
    $("btnPrev").blur?.();
    if (curSlideIdx > 1) {
      await flushPendingScriptSave();
      loadBootstrap(curDeckId, curSlideIdx - 1, false, "first");
    }
  };
  $("btnNext").onclick = async () => {
    $("btnNext").blur?.();
    if (state?.deck && curSlideIdx < state.deck.slide_count) {
      await flushPendingScriptSave();
      loadBootstrap(curDeckId, curSlideIdx + 1, false, "first");
    }
  };

  // Global keyboard shortcuts:
  // - ArrowLeft / ArrowRight: seek audio -5s / +5s (NEVER flip slides!)
  // - ArrowUp / ArrowDown: stream through speech blocks, auto-flowing across previous/next slides at boundaries!
  // - Enter: speak active block; Space: toggle play/pause
  window.addEventListener("keydown", (ev: KeyboardEvent) => {
    if (ev.key === "Escape" && $("guideModal")?.classList.contains("open")) {
      ev.preventDefault();
      closeGuideModal();
      return;
    }
    if (ev.ctrlKey || ev.altKey || ev.metaKey) return;
    const target = ev.target as HTMLElement | null;
    const tag = (target?.tagName || "").toUpperCase();
    const isEditing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target?.isContentEditable === true;
    if (isEditing) return;

    if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      seekAudio(-5);
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      seekAudio(5);
    } else if (ev.key === "ArrowDown") {
      ev.preventDefault();
      stepBlockFlow(1);
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      stepBlockFlow(-1);
    } else if (ev.key === "Enter" && tag !== "BUTTON" && tag !== "AUDIO") {
      ev.preventDefault();
      speakActiveBlock();
    } else if (ev.key === " " && tag !== "BUTTON" && tag !== "AUDIO") {
      ev.preventDefault();
      toggleAudioPlayPause();
    }
  });

  $("btnTtsBlock").onclick = speakActiveBlock;

  $("btnSeekBack").onclick = () => seekAudio(-5);
  $("btnSeekFwd").onclick = () => seekAudio(5);

  $("btnEnTapMode").onclick = () => setEnViewMode("tap");
  $("btnEnEditMode").onclick = () => setEnViewMode("edit");
  $("btnAddSelUnfamiliar").onclick = () => {
    const ed = $<HTMLTextAreaElement>("enEditor");
    const sel = ed.selectionEnd > ed.selectionStart ? ed.value.slice(ed.selectionStart, ed.selectionEnd).trim() : "";
    if (!sel) return setStatus("请先在英文讲稿框中选中一个英文词。", "warn");
    const sent = findSentenceAtOffset(ed.value, ed.selectionStart);
    addClickedWordToUnfamiliar(sel, sent);
  };

  $("btnImportPath").onclick = async () => {
    const p = $<HTMLInputElement>("pptxPathInput").value.trim();
    if (!p) return setStatus("请输入 .pptx 绝对路径。", "warn");
    setStatus("正在硬解析 PPTX 并渲染预览图（首次渲染约 3–10 秒）...");
    importInFlight = true;
    try {
      const res = await callTool("app_import_pptx", {
        file_path: p,
        render_images: $<HTMLInputElement>("chkRenderImgs").checked,
      });
      $("importDrawer").classList.remove("open");
      await loadBootstrap(res.deck_id, 1);
      if (res.render_status === "not_available") openRendererGuideModal();
    } catch (err: any) {
      setStatus(`导入失败：${err.message}`, "err");
    } finally {
      importInFlight = false;
    }
  };

  $("pptxFileInput").onchange = async (ev) => {
    const file = (ev.target as HTMLInputElement).files?.[0];
    if (!file) return;
    setStatus(`正在读取并硬解析 ${file.name}...`);
    const reader = new FileReader();
    reader.onload = async () => {
      importInFlight = true;
      try {
        const b64 = String(reader.result || "").split(",")[1] || "";
        const res = await callTool("app_upload_pptx_base64", {
          filename: file.name,
          data_base64: b64,
          render_images: $<HTMLInputElement>("chkRenderImgs").checked,
        });
        $("importDrawer").classList.remove("open");
        await loadBootstrap(res.deck_id, 1);
        if (res.render_status === "not_available") openRendererGuideModal();
      } catch (err: any) {
        setStatus(`文件导入失败：${err.message}`, "err");
      } finally {
        importInFlight = false;
      }
    };
    reader.readAsDataURL(file);
  };

  const applyLanguagePairChange = async (newSrc: string, newTgt: string, newRole: "source" | "target") => {
    curSourceLang = newSrc || "en";
    curTargetLang = newTgt || (curSourceLang === "en" ? "zh" : "en");
    curActiveRole = newRole;
    pdfLangManualOverride = false;
    $<HTMLSelectElement>("sourceLangSelect").value = curSourceLang;
    $<HTMLSelectElement>("transLangSelect").value = curTargetLang;
    $<HTMLSelectElement>("pdfPrimaryLangSelect").value = getPrimaryLang();
    $<HTMLSelectElement>("pdfCompanionLangSelect").value = getCompanionLang();
    syncEditorsForActiveLanguages("first");
    if (curDeckId) {
      await callTool("app_configure_backend", {
        active_deck_id: curDeckId,
        source_lang: curSourceLang,
        target_lang: curTargetLang,
        active_role: curActiveRole,
      }).catch(() => {});
    }
  };

  $("sourceLangSelect").onchange = () => {
    applyLanguagePairChange($<HTMLSelectElement>("sourceLangSelect").value, $<HTMLSelectElement>("transLangSelect").value, curActiveRole);
  };
  $("transLangSelect").onchange = () => {
    applyLanguagePairChange($<HTMLSelectElement>("sourceLangSelect").value, $<HTMLSelectElement>("transLangSelect").value, curActiveRole);
  };
  $("btnSwapLangs").onclick = () => {
    applyLanguagePairChange(curTargetLang, curSourceLang, curActiveRole);
  };
  $("btnSlotSource").onclick = () => {
    applyLanguagePairChange(curSourceLang, curTargetLang, "source");
  };
  $("btnSlotTarget").onclick = () => {
    applyLanguagePairChange(curSourceLang, curTargetLang, "target");
  };

  $("btnLocalTrans").onclick = () => triggerLocalTranslate();

  $("btnPolishAgent").onclick = triggerDeepPolish;
  $("enEditor").oninput = scheduleSave;
  $("zhEditor").oninput = scheduleSave;

  $("btnTtsPage").onclick = () => {
    if (!curDeckId) {
      openImportGuideModal("合成跟读本页");
      return;
    }
    const lang = $<HTMLSelectElement>("ttsLangSelect").value || getPrimaryLang();
    const txt = getSlideTextForLang(state?.current_slide, lang) || $<HTMLTextAreaElement>("enEditor").value;
    synthesizeText(txt, lang, state?.current_slide?.code || "slide");
  };
  $("btnTtsSel").onclick = () => {
    const ed = $<HTMLTextAreaElement>("enEditor");
    let sel = ed.selectionEnd > ed.selectionStart ? ed.value.slice(ed.selectionStart, ed.selectionEnd).trim() : "";
    if (!sel && window.getSelection) {
      sel = String(window.getSelection()?.toString() || "").trim();
    }
    if (!sel) return setStatus("请先在讲稿中鼠标划选要跟读的句子。", "warn");
    synthesizeText(sel, getPrimaryLang(), (state?.current_slide?.code || "slide") + "_sel");
  };
  $("ttsLangSelect").onchange = () => {
    callTool("app_configure_backend", { tts_default_lang: $<HTMLSelectElement>("ttsLangSelect").value }).catch(() => {});
  };
  $("ttsSpeakerSelect").onchange = () => {
    callTool("app_configure_backend", { tts_speaker: $<HTMLSelectElement>("ttsSpeakerSelect").value }).catch(() => {});
  };
  $("ttsWpmSelect").onchange = () => {
    updateWordCounters();
    callTool("app_configure_backend", { tts_target_wpm: parseFloat($<HTMLSelectElement>("ttsWpmSelect").value) || 0 }).catch(() => {});
  };
  $("btnTtsUnload").onclick = async () => {
    try {
      const res = await callTool("app_tts_unload");
      renderTtsBadge(await callTool("app_tts_status"));
      setStatus(res.unloaded ? "已释放 Qwen3-TTS GPU 显存。" : (res.detail || `显存状态：${res.reason || "未驻留"}`), "ok");
    } catch (err: any) {
      setStatus(`释放显存失败：${err.message}`, "err");
    }
  };
  document.querySelectorAll<HTMLButtonElement>(".rate-btn").forEach((b) => {
    b.onclick = () => {
      playbackRate = parseFloat(b.dataset.rate || "1.0");
      $<HTMLAudioElement>("ttsAudio").playbackRate = playbackRate;
      document.querySelectorAll(".rate-btn").forEach((x) => x.classList.toggle("primary", x === b));
    };
  });
  $("chkLoop").onchange = () => {
    $<HTMLAudioElement>("ttsAudio").loop = $<HTMLInputElement>("chkLoop").checked;
  };

  $("tabUnfamiliar").onclick = () => { activeVocabTab = "unfamiliar"; renderVocab(state?.vocab); };
  $("tabFamiliar").onclick = () => { activeVocabTab = "familiar"; renderVocab(state?.vocab); };
  $("tabAcademic").onclick = () => { activeVocabTab = "academic"; refreshVocabOnly(); };
  $("tabDomain").onclick = () => { activeVocabTab = "domain"; refreshVocabOnly(); };
  $("tabPacks").onclick = () => { activeVocabTab = "packs"; renderVocab(state?.vocab); };
  $("chkUnfamiliarSlideOnly").onchange = () => renderVocab(state?.vocab);
  $("chkHideUnderstood").onchange = () => renderVocab(state?.vocab);
  $("chkFamiliarSlideOnly").onchange = () => renderVocab(state?.vocab);
  $("btnAskAgentExplain").onclick = () => askAgentExplainUnfamiliar();
  $("chkHideMastered").onchange = refreshVocabOnly;
  $("chkHeuristic").onchange = refreshVocabOnly;

  const downloadTextFile = (content: string, filename: string, mime: string) => {
    const blob = new Blob([content || ""], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  };

  const doExportFamiliar = async (fmt: "markdown" | "csv" | "txt") => {
    const slideOnly = $<HTMLInputElement>("chkFamiliarSlideOnly").checked;
    const res = await callTool("app_export_familiar", {
      deck_id: slideOnly ? curDeckId : "",
      slide_index: slideOnly ? curSlideIdx : 0,
      fmt,
    });
    const ext = fmt === "csv" ? "csv" : fmt === "txt" ? "txt" : "md";
    const mime = fmt === "csv" ? "text/csv;charset=utf-8" : fmt === "txt" ? "text/plain;charset=utf-8" : "text/markdown;charset=utf-8";
    downloadTextFile(res.content || "", `familiar_text.${ext}`, mime);
    setStatus(`已导出熟悉文本（${ext.toUpperCase()}）`, "ok");
  };
  $("btnExportFamMd").onclick = () => doExportFamiliar("markdown");
  $("btnExportFamCsv").onclick = () => doExportFamiliar("csv");
  $("btnExportFamTxt").onclick = () => doExportFamiliar("txt");

  const doExport = async (fmt: "markdown" | "csv") => {
    if (activeVocabTab === "familiar") {
      await doExportFamiliar(fmt);
      return;
    }
    if (activeVocabTab === "unfamiliar") {
      const slideOnly = $<HTMLInputElement>("chkUnfamiliarSlideOnly").checked;
      const res = await callTool("app_export_unfamiliar", {
        deck_id: slideOnly ? curDeckId : "",
        slide_index: slideOnly ? curSlideIdx : 0,
        fmt,
      });
      downloadTextFile(
        res.content || "",
        `unfamiliar_vocab.${fmt === "csv" ? "csv" : "md"}`,
        fmt === "csv" ? "text/csv;charset=utf-8" : "text/markdown;charset=utf-8"
      );
      return;
    }
    if (!curDeckId) return;
    const res = await callTool("app_export_vocab", { deck_id: curDeckId, slide_index: curSlideIdx, fmt });
    downloadTextFile(
      res.content || "",
      `${curDeckId}_P${String(curSlideIdx).padStart(2, "0")}_vocab.${fmt === "csv" ? "csv" : "md"}`,
      fmt === "csv" ? "text/csv;charset=utf-8" : "text/markdown;charset=utf-8"
    );
  };
  $("btnExportMd").onclick = () => doExport("markdown");
  $("btnExportCsv").onclick = () => doExport("csv");

  $("impLexFile").onchange = (ev) => {
    const f = (ev.target as HTMLInputElement).files?.[0];
    if (!f) return;
    if (!$<HTMLInputElement>("impLexName").value) $<HTMLInputElement>("impLexName").value = f.name.replace(/\.[^.]+$/, "");
    const r = new FileReader();
    r.onload = () => { $<HTMLTextAreaElement>("impLexText").value = String(r.result || ""); };
    r.readAsText(f, "utf-8");
  };
  $("btnImportLex").onclick = async () => {
    const txt = $<HTMLTextAreaElement>("impLexText").value.trim();
    if (!txt) return setStatus("请粘贴或选择词库文件内容。", "warn");
    try {
      const res = await callTool("app_import_lexicon_pack", {
        source_path_or_text: txt,
        name: $<HTMLInputElement>("impLexName").value.trim() || "Custom Pack",
        category: $<HTMLSelectElement>("impLexCat").value,
        level: $<HTMLInputElement>("impLexLevel").value.trim() || "Custom",
      });
      $<HTMLTextAreaElement>("impLexText").value = "";
      await loadBootstrap(curDeckId, curSlideIdx);
      setStatus(`已热插拔导入词库「${res.name}」（${res.entry_count} 词）`, "ok");
    } catch (err: any) {
      setStatus(`词库导入失败：${err.message}`, "err");
    }
  };

  $("cardSelect").onchange = async () => {
    try {
      await callTool("app_switch_model_card", { card_id: $<HTMLSelectElement>("cardSelect").value });
      await loadBootstrap(curDeckId, curSlideIdx);
      setStatus("已切换翻译模型卡，下方语种菜单已自动更新。", "ok");
    } catch (err: any) {
      setStatus(`切换模型卡失败：${err.message}`, "err");
    }
  };
  $("btnSaveProvider").onclick = async () => {
    try {
      await callTool("app_configure_provider", {
        card_id: $<HTMLSelectElement>("cardSelect").value,
        base_url: $<HTMLInputElement>("epBaseUrl").value.trim(),
        model_id: $<HTMLInputElement>("epModelId").value.trim(),
        api_key_env: $<HTMLInputElement>("epKeyEnv").value.trim(),
        rate_limit_rps: parseFloat($<HTMLInputElement>("epRps").value) || 1.0,
        activate: true,
      });
      await loadBootstrap(curDeckId, curSlideIdx);
      setStatus("Provider 接口配置已更新并生效。", "ok");
    } catch (err: any) {
      setStatus(`保存配置失败：${err.message}`, "err");
    }
  };
  $("btnProbeProvider").onclick = async () => {
    setStatus("正在检测翻译服务连通性...");
    try {
      const p = await callTool("app_probe_provider", { card_id: $<HTMLSelectElement>("cardSelect").value });
      setStatus(
        p.online
          ? `翻译服务在线 (${p.base_url})，已加载模型：${(p.loaded_models || []).join(", ") || p.configured_model}`
          : `翻译服务离线 (${p.base_url})：${p.detail || p.http_status}`,
        p.online ? "ok" : "warn"
      );
    } catch (err: any) {
      setStatus(`连通性测试失败：${err.message}`, "err");
    }
  };
  $("btnSavePrompts").onclick = async () => {
    try {
      await callTool("app_configure_backend", {
        translation_system_prompt: $<HTMLTextAreaElement>("sysPromptTrans").value,
        speech_draft_system_prompt: $<HTMLTextAreaElement>("sysPromptDraft").value,
        polish_system_prompt: $<HTMLTextAreaElement>("sysPromptPolish").value,
        force_system_prompt: $<HTMLInputElement>("chkForceSysPrompt").checked,
      });
      await loadBootstrap(curDeckId, curSlideIdx, true);
      setStatus("系统提示词配置已保存并与主智能体同步生效。", "ok");
    } catch (err: any) {
      setStatus(`保存系统提示词失败：${err.message}`, "err");
    }
  };
  $("btnRegisterCard").onclick = async () => {
    const raw = $<HTMLTextAreaElement>("newCardJson").value.trim();
    if (!raw) return setStatus("请粘贴模型卡 JSON 或路径。", "warn");
    try {
      const res = await callTool("app_register_model_card", { card_json_or_path: raw, activate: true });
      $<HTMLTextAreaElement>("newCardJson").value = "";
      await loadBootstrap(curDeckId, curSlideIdx);
      setStatus(`已注册并激活新模型卡 ${res.card_id} v${res.version}（${res.language_count} 语种）`, "ok");
    } catch (err: any) {
      setStatus(`注册模型卡失败：${err.message}`, "err");
    }
  };

  // Advanced DIY Config Mode handlers
  const syncTtsUrlFromHostPort = () => {
    const h = $<HTMLInputElement>("advTtsHost").value.trim() || "127.0.0.1";
    const p = parseInt($<HTMLInputElement>("advTtsPort").value, 10) || 5055;
    $<HTMLInputElement>("advTtsUrl").value = `http://${h}:${p}`;
  };
  $("advTtsHost").oninput = syncTtsUrlFromHostPort;
  $("advTtsPort").oninput = syncTtsUrlFromHostPort;

  $("chkAdvancedMode").onchange = async () => {
    const enabled = $<HTMLInputElement>("chkAdvancedMode").checked;
    $("advancedConfigPanel").classList.toggle("open", enabled);
    $("advModeBadge").textContent = enabled ? "高级 DIY 已开启" : "基础模式";
    $("advModeBadge").className = enabled ? "badge ok" : "badge";
    try {
      await callTool("app_configure_backend", { advanced_mode: enabled });
      if (enabled) {
        const probe = await callTool("app_probe_audio_stack");
        renderAudioStackProbe(probe);
      }
      setStatus(enabled ? "已开启高级配置模式，可自由 DIY 端口、TTS 引擎与校正组件。" : "已切回基础模式（高级 DIY 参数仍保持生效）。", "ok");
    } catch (err: any) {
      setStatus(`切换高级配置模式失败：${err.message}`, "err");
    }
  };

  $("btnProbeAudioStack").onclick = async () => {
    setStatus("正在探测全部 TTS 引擎与 FFmpeg 音频校正组件...");
    try {
      const probe = await callTool("app_probe_audio_stack");
      renderAudioStackProbe(probe);
      const ts = await callTool("app_tts_status");
      renderTtsBadge(ts);
      setStatus(
        `探测完成：可用主力=${ts.active_ready_provider || "无"} · 推荐校正=${probe.calibration?.recommended_backend || "none"}`,
        ts.any_provider_available ? "ok" : "warn"
      );
    } catch (err: any) {
      setStatus(`探测失败：${err.message}`, "err");
    }
  };

  $("btnSaveAdvanced").onclick = async () => {
    try {
      const fbRaw = $<HTMLInputElement>("advTtsFallbackOrder").value
        .split(",")
        .map((x) => x.trim().toLowerCase())
        .filter(Boolean);
      const payload: AnyObj = {
        advanced_mode: $<HTMLInputElement>("chkAdvancedMode").checked,
        local_web_host: $<HTMLInputElement>("advWebHost").value.trim() || "127.0.0.1",
        local_web_port: parseInt($<HTMLInputElement>("advWebPort").value, 10) || 18560,
        tts_provider: $<HTMLSelectElement>("advTtsProvider").value || "auto",
        tts_fallback_order: fbRaw,
        tts_service_host: $<HTMLInputElement>("advTtsHost").value.trim() || "127.0.0.1",
        tts_service_port: parseInt($<HTMLInputElement>("advTtsPort").value, 10) || 5055,
        tts_service_url: $<HTMLInputElement>("advTtsUrl").value.trim(),
        tts_python_exe: $<HTMLInputElement>("advQwenPyExe").value.trim(),
        tts_server_script: $<HTMLInputElement>("advQwenScript").value.trim(),
        tts_qwen3_model_path: $<HTMLInputElement>("advQwenModel").value.trim(),
        tts_qwen3_device: $<HTMLSelectElement>("advQwenDevice").value || "auto",
        tts_auto_spawn: $<HTMLInputElement>("chkAdvAutoSpawn").checked,
        tts_edge_voice_en: $<HTMLInputElement>("advEdgeEn").value.trim(),
        tts_edge_voice_zh: $<HTMLInputElement>("advEdgeZh").value.trim(),
        tts_kokoro_model_path: $<HTMLInputElement>("advKokoroModel").value.trim(),
        tts_kokoro_voices_path: $<HTMLInputElement>("advKokoroVoices").value.trim(),
        tts_kokoro_voice: $<HTMLInputElement>("advKokoroVoice").value.trim(),
        tts_openai_base_url: $<HTMLInputElement>("advOaiUrl").value.trim(),
        tts_openai_model: $<HTMLInputElement>("advOaiModel").value.trim(),
        tts_openai_voice: $<HTMLInputElement>("advOaiVoice").value.trim(),
        tts_openai_api_key_env: $<HTMLInputElement>("advOaiKeyEnv").value.trim(),
        calibration_backend: $<HTMLSelectElement>("advCalBackend").value || "auto",
        calibration_output_format: $<HTMLSelectElement>("advCalFmt").value || "mp3_64k",
        calibration_enabled: $<HTMLInputElement>("chkAdvCalEnabled").checked,
        calibration_min_tempo: parseFloat($<HTMLInputElement>("advCalMinTempo").value) || 0.78,
        calibration_max_tempo: parseFloat($<HTMLInputElement>("advCalMaxTempo").value) || 1.22,
        calibration_loudness_normalize: $<HTMLInputElement>("chkAdvLoudNorm").checked,
        calibration_target_lufs: parseFloat($<HTMLInputElement>("advCalLufs").value) || -18,
        calibration_ffmpeg_path: $<HTMLInputElement>("advFfmpegPath").value.trim(),
      };
      const res = await callTool("app_configure_backend", payload);
      if (res.state_rev) lastStateRev = res.state_rev;
      await loadBootstrap(curDeckId, curSlideIdx, true);
      const probe = await callTool("app_probe_audio_stack");
      renderAudioStackProbe(probe);
      const ts = await callTool("app_tts_status");
      renderTtsBadge(ts);
      setStatus(
        `✅ 高级 DIY 配置已保存并生效（更新 ${(res.applied || []).length} 项 · 当前可用=${ts.active_ready_provider || "无"} · 校正=${probe.calibration?.recommended_backend || "none"}）`,
        "ok"
      );
    } catch (err: any) {
      setStatus(`保存高级 DIY 配置失败：${err.message}`, "err");
    }
  };
}

function applyThemeFromContext(ctx?: AnyObj) {
  if (!ctx) return;
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.dataset.theme = ctx.theme;
  }
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (ctx.styles?.css?.fonts) applyHostFonts(ctx.styles.css.fonts);
}

async function boot() {
  wireEvents();
  const isHttpProto = window.location.protocol === "http:" || window.location.protocol === "https:";
  const isLocalHost = window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost";
  const isLocalFacade = isHttpProto && isLocalHost && (Boolean(window.location.port) && window.parent === window);

  if (!isLocalFacade) {
    try {
      const app = new App(
        { name: "Prepare for Speech", version: "0.2.0-beta.3" },
        { availableDisplayModes: ["inline", "fullscreen"] },
        { autoResize: false }
      );
      // Register ALL handlers BEFORE connect() per MCP Apps spec
      app.ontoolinput = ({ arguments: args }: AnyObj) => {
        if (args?.deck_id || args?.slide_index) {
          setStatus(`智能体正在调度工作台 (${args.deck_id || ""} P${args.slide_index || 1})...`);
        }
      };
      app.ontoolresult = (result: AnyObj) => {
        const sc = result?.structuredContent as AnyObj | undefined;
        if (sc?.deck_id) {
          loadBootstrap(sc.deck_id, sc.slide_index || 1);
        } else {
          loadBootstrap(curDeckId, curSlideIdx);
        }
      };
      app.onhostcontextchanged = (ctx: AnyObj) => {
        applyThemeFromContext(ctx);
      };

      await Promise.race([
        app.connect(new PostMessageTransport(window.parent, window.parent)),
        new Promise((_, rej) => setTimeout(() => rej(new Error("mcp_connect_timeout")), 12000)),
      ]);
      mcpApp = app;
      transportMode = "mcp";
      applyThemeFromContext(app.getHostContext() as AnyObj | undefined);
      $("modeBadge").textContent = "MCP App 右侧栏";
      $("modeBadge").className = "badge ok";
      await loadBootstrap("", 1);
      startAutoSyncPoller();
      startAutosaveAndUpdateMonitor();
      return;
    } catch (err: any) {
      if (!isHttpProto) {
        $("modeBadge").textContent = "连接失败";
        $("modeBadge").className = "badge err";
        setStatus(`MCP App 握手失败：${err?.message || err}`, "err");
        return;
      }
      // On HTTP origins (e.g. embedded local webview iframe), fall back gracefully to HTTP facade
    }
  }
  transportMode = "http";
  $("modeBadge").textContent = "本地面板模式";
  $("modeBadge").className = "badge";
  await loadBootstrap("", 1);
  startAutoSyncPoller();
  startAutosaveAndUpdateMonitor();
}

boot();
