/** Presentation only: never execute or evaluate the native shell envelope. */
export function displayCommand(command: unknown): string {
  if (Array.isArray(command) && command.every((part) => typeof part === "string")) {
    if (command.length === 3 && /(?:^|\/)(?:bash|zsh|sh|dash|fish)$/.test(command[0])
        && /^-[il]*c$/.test(command[1])) return command[2];
    return command.map((part) => /^[\w./=-]+$/.test(part)
      ? part : JSON.stringify(part)).join(" ");
  }
  if (typeof command !== "string") return "";
  const match = command.match(/^(?:\S*\/)?(?:bash|zsh|sh|dash|fish)\s+-[il]*c\s+([\s\S]+)$/);
  if (!match) return command;
  const argument = match[1];
  if (argument.startsWith("'") && argument.endsWith("'")) {
    const inner = argument.slice(1, -1);
    if (!inner.replaceAll("'\\''", "").includes("'")) {
      return inner.replaceAll("'\\''", "'");
    }
  }
  if (argument.startsWith('"')) {
    try {
      const decoded: unknown = JSON.parse(argument);
      if (typeof decoded === "string") return decoded;
    } catch { /* Keep ambiguous shell quoting verbatim. */ }
  }
  return command;
}

// Only shorten a complete simple command. Operators inside a quoted grep
// pattern are literal. Substitutions, redirects and pipelines need the
// original terminal label, even when the first operand looks like a file.
function simpleArguments(args: string) {
  const words: string[] = [];
  const token = /(?:'([^']*)'|"((?:[^"\\$\x60]|\\.)*)"|([^\s'"\\$\x60;&|<>()]+))(?:[ \t]+|$)/y;
  while (token.lastIndex < args.length) {
    const word = token.exec(args);
    if (!word) return;
    words.push(word[1] ?? word[2] ?? word[3]);
  }
  return words;
}

// Only summarize a single HTTP read. Unknown flags can upload data, change
// the request method or redirect output, including inside short flag bundles.
function simpleCurl(words: string[]) {
  let hasUrl = false;
  for (let i = 0; i < words.length; ++i) {
    const word = words[i];
    if (/^-[fsSLIG]+$|^--(?:fail|silent|show-error|location|head|get)$/.test(word)) continue;
    if (/^(?:-X|--request=)(?:GET|HEAD)$/.test(word)) continue;
    if (word === "-X" || word === "--request") {
      if (words[i + 1] !== "GET" && words[i + 1] !== "HEAD") return false;
      ++i;
    } else {
      if (hasUrl || !/^https?:\/\/\S+$/.test(word)) return false;
      hasUrl = true;
    }
  }
  return hasUrl;
}

export function parseSimpleCommand(command: string) {
  if (command.length > 2048 || /[\r\n]/.test(command)) return;
  const line = command.trim();
  // Limit how much shell syntax we try to interpret. Never inspect quoted
  // scripts or treat a command in a string literal as the primary operation.
  const simple = line.replace(/^(?:(?:cd\s+[\w./~-]+|ls(?:\s+[-\w./~]+)*|set -[a-z]+(?: pipefail)?|\w+=[\w./~-]+)\s*(?:&&|;)\s*)+/, "");
  const match = /^(?:\/[\w./-]+\/)?(git status|cat|sed|rg|grep|find|curl|python3?|ls|head|tail|pwd|wc|stat)(?:\s+(.*))?$/.exec(simple);
  if (!match) return;
  const [, verb, args = ""] = match;
  const words = simpleArguments(args);
  if (!words) return;
  if (verb === "curl" && !simpleCurl(words)) return;
  if (verb === "find" && words.some(word => /^-(?:delete|exec(?:dir)?|ok(?:dir)?|fprint0?|fprintf|fls)$/.test(word))) return;
  if (verb === "rg" && words.some(word => /^--pre(?:=|$)/.test(word))) return;
  if (verb === "sed" && (words.length !== 3 || words[0] !== "-n"
      || !/^\d+(?:,(?:\d+|\$))?p$/.test(words[1]) || words[2].startsWith("-"))) return;
  return { verb, args, words };
}
