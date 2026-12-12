// Pending interactions (approvals, questions, plugin forms) as Telegram cards.

export type Choice =
  | { kind: "decision"; decision: string }
  | { kind: "option"; questionId: string; value: string };
export type Button = { label: string; choice: Choice };
export type Answers = Record<string, { selected: string[]; freeText?: string }>;

const DECISION_LABELS: Record<string, string> = {
  allow_once: "✅ Разрешить",
  allow_for_session: "✅ Разрешить на сессию",
  deny: "❌ Запретить",
};
const CARD_LIMIT = 3500;

function subjectText(subject: any): string {
  switch (subject?.kind) {
    case "command": return `Команда: ${subject.command}${subject.cwd ? `\nПапка: ${subject.cwd}` : ""}`;
    case "file_change": return `Изменение файлов${subject.writeScope ? `: ${subject.writeScope}` : ""}`;
    case "permission_grant": return `Права для ${subject.toolName ?? "инструмента"}: ${JSON.stringify(subject.permissions)}`;
    case "plan": return `План:\n${subject.plan}`;
    case "tool_use": return `Инструмент: ${subject.presentation?.title ?? subject.tool}`;
    default: return "";
  }
}

export function cardText(interaction: any, threadTitle: string, hasButtons: boolean): string {
  const payload = interaction.payload ?? {};
  const where = `в «${threadTitle}»`;
  let text: string;
  if (payload.kind === "approval") {
    text = [`🔐 Нужно разрешение ${where}`, subjectText(payload.subject), payload.reason ? `Причина: ${payload.reason}` : ""]
      .filter(Boolean).join("\n\n");
  } else if (payload.kind === "user_question") {
    const questions = (payload.questions ?? []).map((q: any) => q.prompt + (q.allowFreeText ? "\n(можно ответить текстом: реплаем на это сообщение)" : ""));
    text = [`❓ Вопрос ${where}`, ...questions].join("\n\n");
  } else {
    text = `📝 Нужен ввод ${where}: ${payload.title ?? payload.kind}\n\nОтветь текстом реплаем на это сообщение.`;
  }
  const instruction = hasButtons ? "\n\nНажми нужную кнопку ниже." : "";
  const limit = CARD_LIMIT - instruction.length;
  return (text.length > limit ? text.slice(0, limit - 1) + "…" : text) + instruction;
}

export function cardButtons(interaction: any): Button[] {
  const payload = interaction.payload ?? {};
  if (payload.kind === "approval") {
    return (payload.availableDecisions ?? []).map((decision: string) => ({
      label: DECISION_LABELS[decision] ?? decision,
      choice: { kind: "decision", decision },
    }));
  }
  if (payload.kind === "user_question") {
    const many = (payload.questions ?? []).length > 1;
    return (payload.questions ?? []).flatMap((q: any) => (q.options ?? []).map((o: any) => ({
      label: (many ? `${q.shortLabel ?? q.id}: ` : "") + o.label,
      choice: { kind: "option", questionId: q.id, value: o.value },
    })));
  }
  return [];
}

/** Adds one answer; returns the resolution once every question has an answer. */
export function addAnswer(interaction: any, answers: Answers, questionId: string, answer: { selected: string[]; freeText?: string }) {
  const next: Answers = { ...answers, [questionId]: answer };
  const questions: any[] = interaction.payload?.questions ?? [];
  const done = questions.every((q) => next[q.id]);
  return { answers: next, resolution: done ? { kind: "user_answer" as const, answers: next } : null };
}

/** The first question still waiting for an answer that accepts free text. */
export function freeTextQuestion(interaction: any, answers: Answers): string | null {
  const questions: any[] = interaction.payload?.questions ?? [];
  const open = questions.find((q) => !answers[q.id] && (q.allowFreeText || !(q.options ?? []).length));
  return open?.id ?? null;
}

export const isPluginForm = (interaction: any) => interaction.origin?.kind === "plugin";
