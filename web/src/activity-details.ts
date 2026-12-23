export interface ActivityFile {
  path: string;
  code: string;
  numbers?: string;
  range?: string;
  capped?: boolean;
}

// Recognize only the DSH fs envelope. Never parse file contents as markup,
// and don't guess at line numbers or discard an unfamiliar footer.
export function dshFileRead(output: string): ActivityFile | undefined {
  if (!output.startsWith("<path>") || output.length > 512 * 1024) return;
  const lines = output.replaceAll("\r\n", "\n").split("\n");
  const path = /^<path>(.+)<\/path>$/.exec(lines[0])?.[1];
  if (!path || lines[1] !== "<type>file</type>" || lines[2] !== "<content>"
      || lines.pop() !== "</content>") return;
  const footer = lines.pop() ?? "";
  const end = /^\(End of file - total (\d+) lines\)$/.exec(footer);
  const page = /^\((Output capped\. )?Showing lines (\d+)-(\d+)(?: of (\d+))?\. Use offset=(\d+) to continue\.\)$/.exec(footer);
  if (!end && !page) return;
  if (lines.length === 3 && end?.[1] === "0") return { path, code: "", range: "空文件" };
  if (lines.pop() !== "" || lines.length <= 3) return;
  const numbers: string[] = [];
  const source: string[] = [];
  for (let i = 3; i < lines.length; i++) {
    const row = /^([1-9]\d*): (.*)$/s.exec(lines[i]);
    if (!row || !Number.isSafeInteger(Number(row[1]))) return;
    if (numbers.length && Number(row[1]) !== Number(numbers.at(-1)) + 1) return;
    numbers.push(row[1]);
    source.push(row[2]);
  }
  const first = numbers[0], last = numbers.at(-1)!;
  if (end && last !== end[1]) return;
  if (page && (first !== page[2] || last !== page[3] || +page[5] !== +last + 1
      || (page[4] && +page[4] < +last))) return;
  const total = end?.[1] ?? page?.[4];
  const range = (first === last ? first : first + "–" + last) + (total ? " / " + total : "") + " 行";
  return { path, numbers: numbers.join("\n"), code: source.join("\n"), range, capped: !!page?.[1] };
}

export function dshStopReceipt(output: string, jobId: unknown) {
  const requested = /^requested cancellation of job ([\w.-]+)$/.exec(output);
  const finished = /^job ([\w.-]+) had already finished \[status: ([^\n]+)\]$/.exec(output);
  const id = requested?.[1] ?? finished?.[1];
  if (!id || (jobId != null && jobId !== id)) return;
  return { id, status: finished ? "任务已结束" : "已请求停止", detail: finished?.[2] };
}

// ACP run_command may supply only a rawOutput dictionary. Unwrap the
// wrapper's exact two-field rendering only if the exit code agrees.
export function geminiCommandOutput(content: string, exitCode?: number | null) {
  if (!Number.isInteger(exitCode)) return content;
  const start = "{output: ", end = ", exit_code: " + exitCode + "}";
  if (content.startsWith(start) && content.endsWith(end)) return content.slice(start.length, -end.length);
  return content;
}
