import type { AsyncQuestionSpec } from "./protocol";
import type { Turn } from "./domain/conversation";

export interface SupplementalAnswer { question: string; answer: string }

interface DesktopAnswer extends SupplementalAnswer { messageId: string; index: number }

/** Desktop stores the reply as a tagged user message. Decode only a complete
 * payload. Quoted examples, malformed rows and mixed prompts stay verbatim. */
function desktopAnswers(prompt: string): DesktopAnswer[] | null {
  const start = "<send_user_message_question_reply>";
  const end = "</send_user_message_question_reply>";
  if (!prompt.startsWith(start)) return null;
  const value = prompt.trimEnd();
  if (!value.endsWith(end)) return null;
  try {
    const rows: unknown = JSON.parse(value.slice(start.length, -end.length));
    if (!Array.isArray(rows) || !rows.length || rows.length > 16) return null;
    const answers: DesktopAnswer[] = [];
    for (const row of rows) {
      if (typeof row?.questionItemId !== "string" || typeof row.question !== "string"
          || !row.question.trim() || typeof row.answer !== "string" || !row.answer.trim()) return null;
      const key: unknown = JSON.parse(row.questionItemId);
      if (!Array.isArray(key) || key.length !== 3 || key[0] !== "request_user_input_async") return null;
      const [, messageId, index] = key;
      if (typeof messageId !== "string" || !messageId.trim()
          || !Number.isInteger(index) || index < 0 || index >= 16
          || answers.some(item => item.messageId === messageId && item.index === index)) return null;
      answers.push({ messageId, index, question: row.question, answer: row.answer });
    }
    return answers;
  } catch {
    return null;
  }
}

export function supplementalAnswerPrompt(answers: SupplementalAnswer[]): string {
  return `补充回答：\n\n${answers.map(({ question, answer }) =>
    `问题：${question}\n回答：${answer}`).join("\n\n")}`;
}

/** The envelope already contains the question context needed by the bubble.
 * Parse the complete format, without requiring an earlier history page. This
 * is only formatting: it does not prove which native question was answered. */
function replyEnvelope(prompt: string): SupplementalAnswer[] | null {
  const prefix = "补充回答：\n\n问题：";
  if (!prompt.startsWith(prefix)) return null;
  const parts = prompt.slice(prefix.length).split("\n\n问题：");
  if (parts.length > 16) return null;
  const answers: SupplementalAnswer[] = [];
  for (const part of parts) {
    const separator = part.indexOf("\n回答：");
    if (separator < 0) return null;
    const question = part.slice(0, separator);
    const answer = part.slice(separator + "\n回答：".length);
    if (!question.trim() || !answer || answer !== answer.trim()) return null;
    answers.push({ question, answer });
  }
  return supplementalAnswerPrompt(answers) === prompt ? answers : null;
}

/** Only an exact, unambiguous preceding native question can receive an
 * answered receipt. Matching must remain independent of bubble formatting. */
function matchReply(prompt: string, questions: AsyncQuestionSpec[]): SupplementalAnswer[] | null {
  let rest = prompt.slice("补充回答：\n\n".length);
  const answers: SupplementalAnswer[] = [];
  let next = 0;
  while (rest) {
    const index = questions.findIndex((q, i) =>
      i >= next && rest.startsWith(`问题：${q.title}\n回答：`));
    if (index < 0) return null;
    const question = questions[index].title;
    const body = rest.slice(`问题：${question}\n回答：`.length);
    const boundaries = questions.slice(index + 1).map(q =>
      body.indexOf(`\n\n问题：${q.title}\n回答：`)).filter(i => i >= 0);
    const end = boundaries.length ? Math.min(...boundaries) : body.length;
    const answer = body.slice(0, end);
    if (!answer || answer !== answer.trim()) return null;
    answers.push({ question, answer });
    rest = end === body.length ? "" : body.slice(end + 2);
    next = index + 1;
  }
  return answers.length && supplementalAnswerPrompt(answers) === prompt ? answers : null;
}

export function presentAsyncQuestionReplies(turns: readonly Turn[], pendingReplyId?: string | null) {
  // Compaction/replay can temporarily project one immutable native question in
  // more than one row. A row alias is not a new question or a new answer slot.
  const candidates = new Map<string, AsyncQuestionSpec[]>();
  const questionOwners = new Map<string, string>();
  const replies = new Map<string, SupplementalAnswer[]>();
  const answered = new Set<string>();
  const recordedAnswers = new Map<string, Map<number, string>>();
  const answeredQuestions = new Map<string, Set<number>>();
  for (const turn of turns) {
    const complete = !turn.detailReasons?.includes("prompt_truncated");
    const confirmed = !turn.error && !turn.interrupted && (!pendingReplyId
      || (turn.id !== pendingReplyId && turn.clientMsgId !== pendingReplyId));
    const desktop = complete ? desktopAnswers(turn.prompt) : null;
    const envelope = desktop?.map(({ question, answer }) => ({ question, answer }))
      ?? (complete ? replyEnvelope(turn.prompt) : null);
    if (envelope) replies.set(turn.id, envelope);
    if (desktop && confirmed) {
      for (const { messageId, index, question, answer } of desktop) {
        if (candidates.get(messageId)?.[index]?.title !== question) continue;
        answered.add(messageId);
        const indices = answeredQuestions.get(messageId) ?? new Set<number>();
        const receipts = recordedAnswers.get(messageId) ?? new Map<number, string>();
        answeredQuestions.set(messageId, indices.add(index));
        recordedAnswers.set(messageId, receipts.set(index, answer));
      }
    }
    if (complete && turn.prompt.startsWith("补充回答：\n\n")) {
      const matches = [...candidates].flatMap(([messageId, questions]) => {
        const answers = matchReply(turn.prompt, questions);
        return answers ? [{ messageId, answers }] : [];
      });
      if (matches.length === 1) {
        if (confirmed) {
          answered.add(matches[0].messageId);
          const { messageId, answers } = matches[0];
          const receipts = recordedAnswers.get(messageId) ?? new Map<number, string>();
          const indices = answeredQuestions.get(messageId) ?? new Set<number>();
          candidates.get(messageId)!.forEach((question, index, questions) => {
            const matching = answers.filter(answer => answer.question === question.title);
            // Equal titles cannot identify one selected occurrence after a
            // reload. Retire them only when the whole group was answered.
            if (matching.length > 0 && matching.length === questions.filter(
              candidate => candidate.title === question.title).length) {
              indices.add(index);
              const occurrence = questions.slice(0, index).filter(q => q.title === question.title).length;
              receipts.set(index, matching[occurrence].answer);
            }
          });
          answeredQuestions.set(messageId, indices);
          recordedAnswers.set(messageId, receipts);
        }
      }
    }
    for (const block of turn.blocks) {
      if (block.kind === "text" && block.delivery === "async" && block.questions?.length
          && !candidates.has(block.message_id)) {
        candidates.set(block.message_id, block.questions);
        questionOwners.set(block.message_id, turn.id);
      }
    }
  }
  return { replies, answered, answeredQuestions, questionOwners, recordedAnswers };
}
