/** A reading block's content coordinate, independent of native scroll motion.
 * Keep this separate from follow-output and explicit history/detail anchors. */
interface ReadingBlock {
  node: HTMLElement;
  /** Block top in scroll-content coordinates. */
  top: number;
  answer?: AnswerReadingAnchor;
}

interface AnswerReadingAnchor {
  turnId: string;
  messageIds: string[];
  tag: string;
  text: string;
}

export interface ReadingPosition extends ReadingBlock {
  scope: string;
  turnId?: string;
  /** Other visible blocks can survive an automatic process collapse. */
  fallbacks: ReadingBlock[];
  expandedProcesses: HTMLElement[];
}

// The outer media node survives pending -> ready. Anchoring its source <pre>
// loses the reading position when Mermaid replaces that node with an SVG.
// A nested scroll moves its paragraphs without changing the transcript layout.
// Anchor the viewport itself, including when saving/restoring a bookmark.
// The sticky button moves relative to the content as the reader scrolls.
// Treating that motion as a reflow would undo the user's scroll.
const READING_BLOCKS = ":is(.prose :is(p,li,pre,table,h1,h2,h3,h4,h5,h6),.mermaid-block,.generated-output,"
  + ".message-image-frame,.user-bubble,.turn-process-head:not(.open[data-sticky-process] *),.claude-process-viewport)"
  + ":not(.claude-process-viewport *)";

/** A batch can acquire a new first tool at a page boundary. Anchor the
 * actual call without measuring every step in a long timeline. */
export function processReadingRow(body: HTMLElement, top: number) {
  const rows = body.firstElementChild?.children;
  if (!rows?.length) return;
  const sticky = body.closest(".open[data-sticky-process]")?.querySelector(".turn-process-controls");
  if (sticky) top = Math.max(top, sticky.getBoundingClientRect().bottom);
  let lo = 0, hi = rows.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (rows[mid].getBoundingClientRect().bottom <= top) lo = mid + 1;
    else hi = mid;
  }
  const row = rows[lo] as HTMLElement;
  for (const item of row.querySelectorAll<HTMLElement>("[data-process-item]")) {
    if (item.getBoundingClientRect().bottom > top) return item;
  }
  return row;
}

export function resolveProcessItem(body: HTMLElement, item: HTMLElement) {
  if (body.contains(item)) return item;
  for (const id of [item.dataset.processItem, item.dataset.processAlias]) {
    if (!id) continue;
    const key = CSS.escape(id);
    const match = body.querySelector<HTMLElement>(`[data-process-item="${key}"],[data-process-alias="${key}"]`);
    if (match) return match;
  }
  return null;
}

// A standalone thought can move into a tool step. Its absolutely positioned
// summary stays visible even when the closed details has zero height.
function readingRect(node: HTMLElement) {
  const summary = node.matches(".flow-line > .process-reasoning") && node.querySelector(":scope > summary");
  return (summary || node).getBoundingClientRect();
}

const readingText = (node: HTMLElement) => (node.textContent ?? "").trimStart().slice(0, 160);
const messageIds = (answer: HTMLElement) =>
  [answer.dataset.messageId, answer.dataset.streamMessageId].filter((id): id is string => !!id);

function captureAnswerAnchor(node: HTMLElement): AnswerReadingAnchor | undefined {
  const answer = node.closest<HTMLElement>(".assistant-answer-segment");
  const turnId = answer?.closest<HTMLElement>("[data-turn-id]")?.dataset.turnId;
  const text = readingText(node);
  if (!answer || !turnId || !text) return;
  return { turnId, messageIds: messageIds(answer), tag: node.tagName, text };
}

/** A Markdown/tree replacement can detach every stored DOM node. Resolve only
 * inside the same native/stream message and turn, never by similar prose in
 * another answer. Ambiguous repeated paragraphs deliberately do not match. */
function resolveAnswerAnchor(viewport: HTMLElement, anchor?: AnswerReadingAnchor): HTMLElement | undefined {
  if (!anchor) return;
  const turn = [...viewport.querySelectorAll<HTMLElement>("[data-turn-id]")]
    .find(node => node.dataset.turnId === anchor.turnId);
  return turn && findAnswerBlock(turn, anchor);
}

function findAnswerBlock(turn: HTMLElement, anchor: AnswerReadingAnchor): HTMLElement | undefined {
  const answers = [...turn.querySelectorAll<HTMLElement>(".assistant-answer-segment")]
    .filter(node => messageIds(node).some(id => anchor.messageIds.includes(id)));
  if (answers.length !== 1) return;
  const candidates = [...answers[0].querySelectorAll<HTMLElement>(READING_BLOCKS)]
    .filter(node => node.tagName === anchor.tag && readingText(node) === anchor.text);
  return candidates.length === 1 ? candidates[0] : undefined;
}

export function captureReadingPosition(viewport: HTMLElement, scope: string): ReadingPosition | null {
  const top = viewport.getBoundingClientRect().top;
  const bottom = top + viewport.clientHeight;
  const firstVisible = (nodes: NodeListOf<HTMLElement>) => {
    for (const node of nodes) {
      const rect = node.getBoundingClientRect();
      if (rect.height > 0 && rect.bottom > top && rect.top < bottom) return node;
    }
  };
  const turn = firstVisible(viewport.querySelectorAll<HTMLElement>("[data-turn-id]"));
  if (!turn) return null;
  // Only inspect blocks in a visible turn. A whole-turn anchor cannot keep
  // a paragraph in place when text earlier in that same answer reflows.
  const visible: ReadingBlock[] = [];
  for (const node of turn.querySelectorAll<HTMLElement>(READING_BLOCKS)) {
    const rect = node.getBoundingClientRect();
    if (rect.height <= 0) continue;
    if (rect.top >= bottom) break;
    if (rect.bottom <= top) continue;
    // A limited viewport owns its own scrolling. In full height, a resize
    // above the reader can move a step without moving the viewport at all.
    const row = rect.top < top && node.matches(".claude-process-viewport[data-full]")
      ? processReadingRow(node, top) : undefined;
    visible.push({
      node: row ?? node, top: (row ? readingRect(row).top : rect.top) - top + viewport.scrollTop,
      answer: captureAnswerAnchor(node),
    });
  }
  const primary = visible[0]
    ?? { node: turn, top: turn.getBoundingClientRect().top - top + viewport.scrollTop };
  const answer = visible.find(block => block.node.closest(".assistant-answer-segment"));
  return { scope, turnId: turn.dataset.turnId, ...primary, fallbacks: visible.filter(block => block !== primary),
    expandedProcesses: answer
      ? [...turn.querySelectorAll<HTMLElement>(".turn-process.open")].filter(process =>
          process.getBoundingClientRect().bottom - top + viewport.scrollTop <= answer.top)
      : [],
  };
}

/** Returns only layout displacement. Adding scrollTop cancels any wheel/key
 * movement since capture, so correcting this delta cannot undo that movement. */
export function readingPositionDelta(
  viewport: HTMLElement, position: ReadingPosition,
): number | null {
  const viewportTop = viewport.getBoundingClientRect().top;
  const retained = [position, ...position.fallbacks].flatMap(block => {
    let node: HTMLElement | null | undefined = block.node;
    if (!viewport.contains(node)) {
      if (node.dataset.processItem && position.turnId) {
        const turn = viewport.querySelector<HTMLElement>(`[data-turn-id="${CSS.escape(position.turnId)}"]`);
        node = turn && resolveProcessItem(turn, node);
      } else {
        node = resolveAnswerAnchor(viewport, block.answer);
      }
    }
    if (!node) return [];
    const rect = readingRect(node);
    if (!rect.height) return [];
    return [{ node, previousTop: block.top, answer: captureAnswerAnchor(node),
      top: rect.top - viewportTop + viewport.scrollTop }];
  });
  const collapsed = position.expandedProcesses.some(process =>
    viewport.contains(process) && process.dataset.processAutoCollapsed === "true");
  position.expandedProcesses = position.expandedProcesses.filter(process =>
    viewport.contains(process) && process.classList.contains("open"));
  // Only automatic collapse transfers the anchor to the visible answer.
  // Manual toggles/detail loading still retain the first visible block.
  // A surviving process header cannot anchor the answer below a closed body.
  const primary = (collapsed
    ? retained.find(block => block.node.closest(".assistant-answer-segment")) : undefined)
    ?? retained[0];
  if (!primary) return null;
  const delta = primary.top - primary.previousTop;
  position.node = primary.node;
  position.top = primary.top;
  position.answer = primary.answer;
  position.fallbacks = retained.filter(block => block !== primary).map(({ node, top, answer }) => ({ node, top, answer }));
  return delta;
}

/** A semantic bookmark survives unmount; raw scrollTop alone does not survive
 * virtual-row estimates, a resized sidebar, or new output above the reader. */
export function captureReadingBookmark(viewport: HTMLElement, includeAnswer = false) {
  const reading = captureReadingPosition(viewport, "");
  const turn = reading?.node.closest<HTMLElement>("[data-turn-id]");
  if (!reading || !turn?.dataset.turnId) return null;
  const top = viewport.getBoundingClientRect().top;
  // Use the same outer block list as bookmark restoration.
  const block = reading.node.closest<HTMLElement>(".claude-process-viewport") ?? reading.node;
  return {
    turnId: turn.dataset.turnId,
    // Only an in-place History handoff needs the text match. Navigation
    // memory stores geometry alone.
    ...(includeAnswer && reading.answer ? { answer: reading.answer } : {}),
    blockIndex: [...turn.querySelectorAll(READING_BLOCKS)].indexOf(block),
    offset: block.getBoundingClientRect().top - top,
    turnOffset: turn.getBoundingClientRect().top - top,
    scrollTop: viewport.scrollTop,
  };
}

export function bookmarkedReadingNode(
  turn: HTMLElement, blockIndex: number, answer?: AnswerReadingAnchor,
): HTMLElement {
  // A newly materialized process header changes the ordinal of every
  // subsequent block. Prefer a unique match in the same answer.
  const block = answer && findAnswerBlock(turn, answer);
  if (block) return block;
  return turn.querySelectorAll<HTMLElement>(READING_BLOCKS)[blockIndex] ?? turn;
}
