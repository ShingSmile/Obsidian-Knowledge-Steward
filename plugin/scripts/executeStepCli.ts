// 只给测试用（W6a 往返测试 backend/tests/test_writeback_compile_roundtrip.py）：
// 从标准输入读 {"data": 笔记全文, "step": WritebackStep}，调真实的 executeStepOnText，
// 把 {"text": 执行后的全文, "result": StepAckRequest} 写到标准输出。
// 不进插件的打包入口（esbuild 只打 src/main.ts），也不在 tsconfig 的 include 里。
// 用法：node plugin/scripts/executeStepCli.ts < input.json

import type { WritebackStep } from "../src/writeback/relationContracts.ts";
import { executeStepOnText } from "../src/writeback/stepExecutor.ts";

interface CliInput {
  data: string;
  step: WritebackStep;
}

async function readStdin(): Promise<string> {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) {
    chunks.push(typeof chunk === "string" ? Buffer.from(chunk, "utf8") : chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function main(): Promise<void> {
  const input = JSON.parse(await readStdin()) as CliInput;
  if (typeof input !== "object" || input === null || typeof input.data !== "string") {
    process.stderr.write('input must be a JSON object with a string "data" and a "step"\n');
    process.exitCode = 2;
    return;
  }
  const execution = executeStepOnText(input.data, input.step);
  process.stdout.write(JSON.stringify({ text: execution.text, result: execution.result }));
}

await main();
