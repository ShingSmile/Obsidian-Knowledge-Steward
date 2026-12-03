// 预览页的错误登记（W10 A，只给审批面板预览用，不进正式的 main.js）。
// 替身缺接口、假后端收到意外的调用、页面里有未捕获的异常，都记到这里，并写到 <html data-preview-error="…">；
// 截图脚本（scripts/panelPreview.mjs）读到就报错退出。先登记再抛出：抛出的错误可能被面板自己的
// try/catch 吞掉、画成一句界面上的报错，那样截图看起来“正常”，其实是残缺的面板。

const errors: string[] = [];

export class PreviewShimError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "PreviewShimError";
  }
}

export function reportPreviewError(message: string): void {
  errors.push(message);
  document.documentElement.setAttribute("data-preview-error", errors.join(" | "));
}

export function previewErrors(): readonly string[] {
  return errors;
}

/** 面板用到了替身没实现的东西：登记并抛出。 */
export function previewMissing(what: string): never {
  return previewFail(
    `预览替身没有实现 ${what}。面板用到了它：先在 plugin/preview/ 的替身里照真实行为补上，再出截图。`
  );
}

/** 预览里出现了不该有的情况（夹具不对、按钮找不到、假后端收到意外的调用）：登记并抛出。 */
export function previewFail(message: string): never {
  reportPreviewError(message);
  throw new PreviewShimError(message);
}
