import "katex/dist/katex.min.css";

import type {} from "micromark-extension-math"; // Registers math token types.
import type { Options as ReactMarkdownOptions } from "react-markdown";
import rehypeKatex from "rehype-katex";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import type {} from "remark-parse"; // Registers the micromark extension data type.
import type { Processor } from "unified";
import { isCurrencyMathSpan } from "./markdown-math-delimiters";

type RemarkPlugins = NonNullable<ReactMarkdownOptions["remarkPlugins"]>;
type RehypePlugins = NonNullable<ReactMarkdownOptions["rehypePlugins"]>;

function remarkMathWithCurrency(this: Processor) {
  remarkMath.call(this, { singleDollarTextMath: true });
  const dollar = this.data("micromarkExtensions")?.at(-1)?.text?.["$".charCodeAt(0)];
  if (!dollar || Array.isArray(dollar)) return;

  const tokenizeMath = dollar.tokenize;
  dollar.tokenize = function (effects, ok, nok) {
    return tokenizeMath.call(this, effects, (code) => {
      // Roll back the inline math construct so Markdown can parse the original text.
      const token = this.events.at(-1)?.[1];
      if (token?.type === "mathText") {
        const span = this.sliceSerialize(token);
        if (!span.startsWith("$$") && isCurrencyMathSpan(span.slice(1, -1), code)) {
          return nok(code);
        }
      }
      return ok(code);
    }, nok);
  };
}

export const remarkPlugins: RemarkPlugins = [remarkGfm, remarkMathWithCurrency];

export const rehypePlugins: RehypePlugins = [
  [rehypeKatex, {
    trust: false,
    strict: "warn",
    maxSize: 10,
    maxExpand: 1_000,
    output: "htmlAndMathml",
  }],
];
