import fs from "node:fs";
import path from "node:path";

import type { App } from "obsidian";

// 读写真实目录的假 App，演示（scripts/writebackFailureDemo.ts）和测试共用。本机没有 Obsidian，
// 只有它是假的：执行器（stepExecutor.ts 的 runWritebackStep）用到的 App 成员只有
// vault.getAbstractFileByPath 和 vault.process，这里照它们的语义实现，笔记就是目录里的真实文件。
// 不进插件的打包入口（esbuild 只打 src/main.ts 引到的文件）。

export interface DirBackedVaultFile {
  path: string;
  name: string;
  basename: string;
  extension: string;
  stat: { ctime: number; mtime: number; size: number };
}

export interface DirBackedApp {
  app: App;
  /** 笔记目录的绝对路径。 */
  root: string;
  /** vault.process 被调用的次数（按笔记路径）。 */
  processCalls(vaultPath: string): number;
}

/**
 * vault.getAbstractFileByPath(p)：p 是库内相对路径（"/" 分隔），对应 root 下的普通文件时返回文件对象
 * （path、name、basename、extension、stat），否则 null；越出 root 的路径一律当作不存在。
 *
 * vault.process(file, fn)：读出全文（UTF-8，BOM 原样留在字符串里）→ 同步调一次 fn → 把 fn 的返回值写回
 * （和 stepExecutor.test.ts 里的假 vault 一样，返回值和原文相同时也写，字节不变）→ 返回写入的内容。
 * 读、回调、写之间没有 await，所以对同一个进程里的其他代码是原子的。fn 抛错时不写，错误照常抛出。
 */
export function createDirBackedApp(rootDir: string): DirBackedApp {
  const root = path.resolve(rootDir);
  const calls = new Map<string, number>();

  const resolveInside = (vaultPath: string): string | null => {
    if (typeof vaultPath !== "string" || vaultPath === "" || path.isAbsolute(vaultPath)) {
      return null;
    }
    const full = path.resolve(root, ...vaultPath.split("/"));
    return full.startsWith(root + path.sep) ? full : null;
  };

  const fileFor = (vaultPath: string): DirBackedVaultFile | null => {
    const full = resolveInside(vaultPath);
    if (full === null) {
      return null;
    }
    let stat: fs.Stats;
    try {
      stat = fs.statSync(full);
    } catch {
      return null;
    }
    if (!stat.isFile()) {
      return null;
    }
    const name = path.posix.basename(vaultPath);
    const extension = path.posix.extname(name).replace(/^\./, "");
    return {
      path: vaultPath,
      name,
      basename: extension ? name.slice(0, -(extension.length + 1)) : name,
      extension,
      stat: { ctime: stat.ctimeMs, mtime: stat.mtimeMs, size: stat.size }
    };
  };

  const vault = {
    getAbstractFileByPath: (vaultPath: string): DirBackedVaultFile | null => fileFor(vaultPath),
    process: async (file: { path: string }, fn: (data: string) => string): Promise<string> => {
      const full = resolveInside(file.path);
      if (full === null) {
        throw new Error(`File is outside the vault: ${file.path}`);
      }
      calls.set(file.path, (calls.get(file.path) ?? 0) + 1);
      const data = fs.readFileSync(full, "utf8");
      const output = fn(data);
      fs.writeFileSync(full, output, "utf8");
      return output;
    }
  };

  return {
    app: { vault } as unknown as App,
    root,
    processCalls: (vaultPath) => calls.get(vaultPath) ?? 0
  };
}
