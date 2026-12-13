const DOLLAR_AMOUNT = /^(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)/;
const MARKDOWN_OR_HAN_PROSE = /^\s*(?:[\p{Script=Han}，。！？；：、]|\*\*|__)/u;
const SPACED_PROSE = /^(?:[,.;:!?]\s*|\s+)(?:\p{L}{2,}(?=\s|[,.;:!?])|$)/u;

/** A price can borrow a later dollar from another price or an inline formula. */
export function isCurrencyMathSpan(body: string, nextCode: number | null): boolean {
  const amount = DOLLAR_AMOUNT.exec(body);
  if (!amount) return false;
  if (nextCode !== null && nextCode >= 48 && nextCode <= 57) return true;

  const afterAmount = body.slice(amount[0].length);
  return MARKDOWN_OR_HAN_PROSE.test(afterAmount)
    || (/\s$/.test(afterAmount) && SPACED_PROSE.test(afterAmount));
}
