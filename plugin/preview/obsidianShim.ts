// Obsidian 的替身：只给审批面板的预览用（W10 A）。打包预览时 esbuild 把 `obsidian` 指到这个文件
// （scripts/panelPreview.mjs）；正式的 main.js 不打包它（esbuild.config.mjs 的入口只有 src/main.ts，
// `obsidian` 在那里是 external）。
//
// 只实现面板（src/views/RelationProposalView.ts）实际用到的：
//   - ItemView / WorkspaceLeaf：contentEl、containerEl、app、leaf、registerDomEvent、registerEvent；
//   - app.workspace：on("active-leaf-change")、offref、getActiveViewOfType；
//   - Obsidian 加在 DOM 上的小方法：createEl、createDiv、createSpan（选项只认 cls、text、attr、type、
//     placeholder）、empty、addClass。
// 其余一律“缺了就报错”：面板的 this、app、app.workspace、leaf 读到没实现的键就抛错；Obsidian 加在 DOM、
// 内置对象上的其他方法和全局函数都装成抛错的桩。错误记到 <html data-preview-error>，截图脚本据此失败。

import type * as Obsidian from "obsidian";

import { previewMissing } from "./previewErrors.ts";

/** 只能读已有的键；读到没有的键就报错（面板用到了替身没实现的接口）。 */
export function strict<T extends object>(target: T, label: string): T {
  return new Proxy(target, {
    get(object, key, receiver) {
      if (typeof key === "symbol" || key in object) {
        return Reflect.get(object, key, receiver);
      }
      // `await x` 和 JSON.stringify 会探这两个键；对象本来就没有它们，照实返回 undefined。
      if (key === "then" || key === "toJSON") {
        return undefined;
      }
      return previewMissing(`${label}.${key}`);
    }
  });
}

// ---------------------------------------------------------------- DOM 小方法

const SUPPORTED_INFO_KEYS = new Set(["cls", "text", "attr", "type", "placeholder"]);

function addClassList(el: Element, classes: readonly string[]): void {
  const names = classes.filter((name) => name.length > 0);
  if (names.length > 0) {
    el.classList.add(...names);
  }
}

function applyInfo(el: HTMLElement, info: DomElementInfo | string | undefined): void {
  if (info === undefined) {
    return;
  }
  if (typeof info === "string") {
    // Obsidian：传字符串就是 cls。
    addClassList(el, info.split(/\s+/));
    return;
  }
  for (const key of Object.keys(info)) {
    if (!SUPPORTED_INFO_KEYS.has(key)) {
      previewMissing(`createEl 的选项 ${key}`);
    }
  }
  if (info.cls !== undefined) {
    // “可以是空格分隔的字符串，也可以是字符串数组”（obsidian.d.ts）。
    addClassList(el, Array.isArray(info.cls) ? info.cls : info.cls.split(/\s+/));
  }
  if (info.text !== undefined) {
    if (typeof info.text !== "string") {
      previewMissing("createEl 的 text 传 DocumentFragment");
    }
    el.textContent = info.text;
  }
  if (info.attr !== undefined) {
    for (const [name, value] of Object.entries(info.attr)) {
      if (value === null) {
        el.removeAttribute(name);
      } else {
        el.setAttribute(name, String(value));
      }
    }
  }
  if (info.type !== undefined) {
    el.setAttribute("type", info.type);
  }
  if (info.placeholder !== undefined) {
    el.setAttribute("placeholder", info.placeholder);
  }
}

function createChild<K extends keyof HTMLElementTagNameMap>(
  parent: Node,
  tag: K,
  info: DomElementInfo | string | undefined,
  callback: ((el: HTMLElementTagNameMap[K]) => void) | undefined
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  applyInfo(el, info);
  parent.appendChild(el);
  callback?.(el);
  return el;
}

function defineThrowingMethods(target: object, owner: string, names: readonly string[]): void {
  for (const name of names) {
    if (name in target) {
      continue; // 不盖掉浏览器自带的同名方法，也不盖掉上面实现过的。
    }
    Object.defineProperty(target, name, {
      configurable: true,
      enumerable: false,
      writable: true,
      value: function previewMissingMethod(): never {
        return previewMissing(`Obsidian 加在 ${owner} 上的 ${name}()`);
      }
    });
  }
}

function defineThrowingGetters(target: object, owner: string, names: readonly string[]): void {
  for (const name of names) {
    if (name in target) {
      continue;
    }
    Object.defineProperty(target, name, {
      configurable: true,
      enumerable: false,
      get(): never {
        return previewMissing(`Obsidian 加在 ${owner} 上的 ${name}`);
      }
    });
  }
}

function installDomHelpers(): void {
  Node.prototype.createEl = function createEl<K extends keyof HTMLElementTagNameMap>(
    this: Node,
    tag: K,
    info?: DomElementInfo | string,
    callback?: (el: HTMLElementTagNameMap[K]) => void
  ): HTMLElementTagNameMap[K] {
    return createChild(this, tag, info, callback);
  };
  Node.prototype.createDiv = function createDiv(
    this: Node,
    info?: DomElementInfo | string,
    callback?: (el: HTMLDivElement) => void
  ): HTMLDivElement {
    return createChild(this, "div", info, callback);
  };
  Node.prototype.createSpan = function createSpan(
    this: Node,
    info?: DomElementInfo | string,
    callback?: (el: HTMLSpanElement) => void
  ): HTMLSpanElement {
    return createChild(this, "span", info, callback);
  };
  Node.prototype.empty = function empty(this: Node): void {
    while (this.lastChild) {
      this.removeChild(this.lastChild);
    }
  };
  Element.prototype.addClass = function addClass(this: Element, ...classes: string[]): void {
    addClassList(this, classes);
  };

  // obsidian.d.ts 里 `declare global` 声明的其余方法：面板没用到，装成抛错的桩。
  defineThrowingMethods(Node.prototype, "Node", [
    "detach", "insertAfter", "indexOf", "setChildrenInPlace", "appendText", "instanceOf", "createSvg"
  ]);
  defineThrowingGetters(Node.prototype, "Node", ["doc", "win", "constructorWin"]);
  defineThrowingMethods(Element.prototype, "Element", [
    "getText", "setText", "addClasses", "removeClass", "removeClasses", "toggleClass", "hasClass",
    "setAttr", "setAttrs", "getAttr", "matchParent", "getCssPropertyValue", "isActiveElement",
    "find", "findAll", "findAllSelf"
  ]);
  defineThrowingMethods(HTMLElement.prototype, "HTMLElement", [
    "show", "hide", "toggle", "toggleVisibility", "isShown", "setCssStyles", "setCssProps",
    "on", "off", "onClickEvent", "onNodeInserted", "onWindowMigrated", "trigger"
  ]);
  defineThrowingGetters(HTMLElement.prototype, "HTMLElement", ["innerWidth", "innerHeight"]);
  defineThrowingMethods(Document.prototype, "Document", ["on", "off"]);
  defineThrowingMethods(String.prototype, "String", ["contains", "format"]);
  defineThrowingMethods(Array.prototype, "Array", ["first", "last", "contains", "remove", "shuffle", "unique"]);
  defineThrowingMethods(Array, "Array", ["combine"]);
  defineThrowingMethods(Object, "Object", ["isEmpty", "each"]);
  defineThrowingMethods(Math, "Math", ["clamp", "square"]);
  defineThrowingMethods(Number, "Number", ["isNumber"]);
  defineThrowingMethods(String, "String", ["isString"]);
  defineThrowingMethods(globalThis, "window", [
    "createEl", "createDiv", "createSpan", "createSvg", "createFragment", "fish", "fishAll", "isBoolean",
    "ajax", "ajaxPromise", "ready", "sleep", "nextFrame"
  ]);
  defineThrowingGetters(globalThis, "window", ["activeWindow", "activeDocument"]);
}

installDomHelpers();

// ---------------------------------------------------------------- App、Workspace、事件

type WorkspaceCallback = (...data: unknown[]) => unknown;

/** Obsidian 的 EventRef 是不透明的；这里记下怎么解除。 */
const eventRefDetach = new WeakMap<object, () => void>();

interface PreviewWorkspace {
  on(name: string, callback: WorkspaceCallback): object;
  offref(ref: object): void;
  getActiveViewOfType<T>(type: abstract new (...args: never[]) => T): T | null;
}

interface PreviewApp {
  workspace: PreviewWorkspace;
}

function createPreviewApp(getActiveView: () => unknown): PreviewApp {
  const listeners = new Set<WorkspaceCallback>();
  const workspace: PreviewWorkspace = {
    on(name, callback) {
      if (name !== "active-leaf-change") {
        previewMissing(`app.workspace.on("${name}")`);
      }
      listeners.add(callback);
      const ref = {};
      eventRefDetach.set(ref, () => listeners.delete(callback));
      return ref;
    },
    offref(ref) {
      eventRefDetach.get(ref)?.();
    },
    getActiveViewOfType<T>(type: abstract new (...args: never[]) => T): T | null {
      const active = getActiveView();
      return active instanceof type ? active : null;
    }
  };
  return strict({ workspace: strict(workspace, "app.workspace") }, "app");
}

// ---------------------------------------------------------------- Component、View、ItemView、WorkspaceLeaf

export class Component {
  private readonly previewCleanups: Array<() => unknown> = [];

  register(callback: () => unknown): void {
    this.previewCleanups.push(callback);
  }

  registerEvent(ref: object): void {
    const detach = eventRefDetach.get(ref);
    if (!detach) {
      previewMissing("registerEvent 收到的不是 app.workspace.on 返回的 EventRef");
    }
    this.register(detach);
  }

  registerDomEvent(
    el: EventTarget,
    type: string,
    callback: (event: Event) => unknown,
    options?: boolean | AddEventListenerOptions
  ): void {
    el.addEventListener(type, callback, options);
    this.register(() => el.removeEventListener(type, callback, options));
  }
}

export class WorkspaceLeaf {
  readonly app: PreviewApp;

  constructor(app: PreviewApp) {
    this.app = app;
    return strict(this, "WorkspaceLeaf");
  }
}

export abstract class View extends Component {
  app: PreviewApp;
  leaf: WorkspaceLeaf;
  containerEl: HTMLElement;

  constructor(leaf: WorkspaceLeaf) {
    super();
    this.leaf = leaf;
    this.app = leaf.app;
    this.containerEl = document.createElement("div");
    this.containerEl.className = "workspace-leaf-content";
  }

  abstract getViewType(): string;
  abstract getDisplayText(): string;

  protected async onOpen(): Promise<void> {}

  protected async onClose(): Promise<void> {}
}

export abstract class ItemView extends View {
  contentEl: HTMLElement;

  constructor(leaf: WorkspaceLeaf) {
    super(leaf);
    // Obsidian 的结构：containerEl（.workspace-leaf-content）> contentEl（.view-content）。
    // 侧栏里 .view-header 不显示，这里不画。
    this.contentEl = document.createElement("div");
    this.contentEl.className = "view-content";
    this.containerEl.appendChild(this.contentEl);
    // 面板的 this 也是“缺了就报错”：读到这里没有、面板自己也没定义的键就抛错。
    return strict(this, "面板的 this（ItemView）");
  }
}

// ---------------------------------------------------------------- 预览入口用的

export interface PreviewWorkbench {
  /** 交给面板构造函数的叶子（类型按真实 Obsidian 标注，运行时是上面的替身）。 */
  leaf: Obsidian.WorkspaceLeaf;
  /** app.workspace.getActiveViewOfType 返回谁（Obsidian 里是当前激活的面板）。 */
  setActiveView(view: object | null): void;
}

export function createPreviewWorkbench(): PreviewWorkbench {
  let activeView: object | null = null;
  const app = createPreviewApp(() => activeView);
  const leaf = new WorkspaceLeaf(app);
  return {
    leaf: leaf as unknown as Obsidian.WorkspaceLeaf,
    setActiveView(view) {
      activeView = view;
    }
  };
}
