// 打包预览时，Node 内置模块 `crypto`、`child_process` 指到这里（浏览器里没有它们；W10 A）。
// 面板的依赖链会把它们带进来：proposalRunner → stepExecutor → fingerprint 用 crypto.createHash 算笔记指纹，
// backend/runtime 用 child_process.spawn 启动后端。预览里都走不到：假后端不下发写入步骤（执行器不会被调用），
// 后端状态由假客户端的 /health 给出（不会启动进程）。真走到了就报错，不悄悄返回假值。

import { previewMissing } from "./previewErrors.ts";

export function createHash(): never {
  return previewMissing("Node 的 crypto.createHash（执行器算笔记指纹时用；预览的假后端不下发写入步骤，不该走到这里）");
}

export function spawn(): never {
  return previewMissing("Node 的 child_process.spawn（启动后端时用；预览里后端由假客户端代替，不该走到这里）");
}
