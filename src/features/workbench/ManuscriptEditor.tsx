import { useEffect, useRef, useState, type Dispatch, type ReactNode, type SetStateAction } from "react";
import { ClipboardCheck, FileInput, FileText, Languages, Maximize2, Minimize2, Redo2, Timer, Undo2, X } from "lucide-react";
import type { JobPreflightResult } from "../../types";
import { languageLabel } from "../voices/voiceUtils";
import { PREVIEW_TEXT_LIMIT, preserveEditor, type WorkbenchFormState } from "./WorkbenchForm";

export function StudioDialog({ title, onClose, children }: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog ref={ref} className="studio-dialog" aria-label={title} onCancel={onClose}>
      <header><h2>{title}</h2>
        <button type="button" aria-label="关闭" onClick={onClose}><X size={18}/></button>
      </header>
      {children}
    </dialog>
  );
}

export function ManuscriptEditor({ form, onChange, onChoose, onCheck, preflight, onPreview, previewing }: {
  form: WorkbenchFormState;
  onChange: Dispatch<SetStateAction<WorkbenchFormState>>;
  onChoose: () => Promise<void>;
  onCheck: () => void;
  preflight: JobPreflightResult | null;
  onPreview: (value: string) => Promise<void>;
  previewing: boolean;
}) {
  const editor = useRef<HTMLTextAreaElement>(null);
  const [focusMode, setFocusMode] = useState(false);
  const [popup, setPopup] = useState<"pause" | "sample" | "path" | null>(null);
  const [sample, setSample] = useState("");
  const [path, setPath] = useState("");
  const fromFile = Boolean(form.inputPath);
  const count = fromFile ? preflight?.raw_text_characters : form.inputText.length;
  const estimate = preflight?.estimated_billable_characters;
  const chinese = /^(zh|ja|yue)/i.test(form.language);
  const close = () => setPopup(null);
  useEffect(() => {
    if (!focusMode) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !popup) setFocusMode(false);
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [focusMode, popup]);

  // Preserve WebView2's native undo history, including text inserted by the toolbar.
  function edit(command: "undo" | "redo" | "insertText", text = "") {
    const field = editor.current;
    if (!field) return;
    field.focus();
    if (command === "insertText") field.selectionStart = field.selectionEnd;
    if (!document.execCommand(command, false, text) && command === "insertText") {
      field.setRangeText(text, field.selectionEnd, field.selectionEnd, "end");
      const inputText = field.value;
      onChange(current => ({ ...current, inputText }));
    }
  }
  function openSample() {
    const field = editor.current;
    const selected = field?.value.slice(field.selectionStart, field.selectionEnd).trim();
    setSample((selected || form.previewText || form.inputText.trim()).slice(0, PREVIEW_TEXT_LIMIT));
    setPopup("sample");
  }
  function restore() {
    onChange(current => ({
      ...current, inputPath: "", inputText: current.editorDraft?.text ?? "",
      displayName: current.editorDraft?.name ?? "", editorDraft: undefined,
    }));
  }
  return (
    <section className={"studio-editor file-drop-zone" + (focusMode ? " is-focused" : "")}
      data-file-drop-slot="synthesis-manuscript">
      <div className="editor-tools">
        <button className="import-button" type="button" onClick={() => void onChoose()}>
          <FileInput size={16}/> 导入文稿
        </button>
        <button type="button" title="手动输入文件路径" onClick={() => { setPath(form.inputPath); setPopup("path"); }}>
          <FileText size={16}/> 路径
        </button>
        {!fromFile && <button type="button" onClick={() => setPopup("pause")}>
          <Timer size={16}/> 插入停顿
        </button>}
        <button type="button" title="选中一段文字检查读音" onClick={openSample}>
          <Languages size={16}/> 读音
        </button>
        <div className="spacer"/>
        {!fromFile && <>
          <button aria-label="撤销" title="撤销 Ctrl+Z" type="button" onClick={() => edit("undo")}><Undo2 size={16}/></button>
          <button aria-label="重做" title="重做 Ctrl+Y" type="button" onClick={() => edit("redo")}><Redo2 size={16}/></button>
        </>}
        <button type="button" aria-label={focusMode ? "退出专注" : "专注编辑"} title={focusMode ? "退出专注 Esc" : "专注编辑"}
          onClick={() => setFocusMode(value => !value)}>
          {focusMode ? <Minimize2 size={16}/> : <Maximize2 size={16}/>}
        </button>
      </div>
      <h1 aria-label="新建任务">
        <input className="studio-title" placeholder="未命名文稿" aria-label="任务名称" value={form.displayName}
          onChange={event => {
            const displayName = event.target.value;
            onChange(current => ({ ...current, displayName }));
          }}/>
      </h1>
      {fromFile ? <div className="studio-file">
        <FileText size={34}/>
        <strong>已选择文件</strong><span>{form.inputPath}</span>
        <p>合成时直接读取原文件。切回文字稿后不会再读取此文件。</p>
        <button type="button" onClick={restore}>{form.editorDraft?.text ? "恢复文字稿" : "切换到文字稿"}</button>
      </div> : <textarea ref={editor} className="studio-copy" aria-label="文稿正文" spellCheck={false}
        placeholder="在这里输入或粘贴文稿，也可以拖入 TXT、DOCX、SSML 或 MD 文件。"
        maxLength={2_000_000} value={form.inputText} onChange={event => {
          const inputText = event.target.value;
          onChange(current => ({ ...current, inputText }));
        }}/>}
      <div className="editor-meta">
        <span>{fromFile ? "文件" : "纯文本"} · {languageLabel(form.language)}</span>
        <button type="button" onClick={onCheck}><ClipboardCheck size={14}/>提交预检
          {estimate != null && " · 预计 " + estimate.toLocaleString() + " 字符"}
        </button>
        <span>{count == null ? "待估算" : count.toLocaleString() + " 字"}</span>
      </div>
      {popup === "path" && <StudioDialog title="稿件文件路径" onClose={close}>
        <label className="field"><span>稿件文件</span>
          <input value={path} placeholder="选择 .txt / .docx / .ssml / .md" onChange={event => setPath(event.target.value)}/>
        </label>
        <button className="primary-button" disabled={!path.trim()} type="button" onClick={() => {
          const inputPath = path.trim();
          onChange(current => ({
            ...current, editorDraft: preserveEditor(current), inputPath, inputText: "",
            displayName: inputPath.split(/[\\/]/).pop()?.replace(/\.[^.]+$/, "") || "",
          }));
          close();
        }}>使用此文件</button>
      </StudioDialog>}
      {popup === "pause" && <StudioDialog title="插入停顿" onClose={close}>
        <p>在光标处插入标点或换行。实际停顿时长由音色和语速决定。</p>
        <div className="pause-options">{[["短停顿", chinese ? "，" : ", "], ["句末", chinese ? "。" : ". "], ["分段", "\n\n"]].map(([label, text]) =>
          <button type="button" key={label} onClick={() => {
            close();
            requestAnimationFrame(() => edit("insertText", text));
          }}>{label}</button>)}</div>
      </StudioDialog>}
      {popup === "sample" && <StudioDialog title="检查读音" onClose={close}>
        <label className="field"><span>试听文本 · {sample.length} / {PREVIEW_TEXT_LIMIT}</span>
          <textarea value={sample} maxLength={PREVIEW_TEXT_LIMIT} onChange={event => setSample(event.target.value)}/>
        </label>
        <p>优先使用选中的文字。修改试听文本不会改变原稿。试听会消耗 Azure 字符额度。</p>
        <button className="primary-button" disabled={previewing || !sample.trim()} type="button"
          onClick={() => { close(); void onPreview(sample); }}>确认试听</button>
      </StudioDialog>}
    </section>
  );
}
