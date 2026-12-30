# EPE — In-App Help

## Contents

- [Quick start](#quick-start)
- [Wireless targets](#wireless-targets)
- [Transform](#transform)
- [From media](#from-media)
- [Instruct edit](#instruct-edit)
- [Editor tools](#editor-tools)
- [Library](#library)

## Quick start

**1.** Open **⚙ AI Setup** (title bar) and pick your Ollama model.  
**2.** Under **Wireless targets**, click **+ Add target** and select your CLIP Text Encode node(s).  
**3.** Write your prompt in the editor, or just a few keywords.  
**4.** Press **Enhance** to make a prompt more precise, or **Create Prompt** to build one from keywords.  
**5.** Queue your workflow — the prompt is injected into your targets automatically.

> Tip: Enhance adds nothing new to the scene. If you want something in the picture, name it in the prompt first.

## Wireless targets

Wireless targets send your prompt into text widgets elsewhere in the workflow — no wires needed.
- Click **+ Add target** and pick a node (e.g. CLIP Text Encode, Text Widget). On every queue, the current prompt is injected into all targets automatically based on the selected tab.
- The badge by the title shows how many targets are active.
- Prefer to wire it yourself? Use EPE as a prompt editor only — skip targets, then copy the prompt and paste it into your node manually.

## Transform

**Enhance** — rewrites the current tab's prompt for MOSS-Image. It adds detail to the people and things you named, above all poses, hands and who touches what, and is told not to add new people, objects or background items.  
**Create Prompt** — turns a few keywords into a complete prompt. It may choose a setting, framing and light where you gave none.  
**Variations** — 3 alternative takes in different styles. Find it under **Options ▾** on a result, and on saved prompts.

> Tip: results appear in the editor for review — keep one with **Use this**, add it to what you had with **Append**, or reject it with **Discard**, which puts your prompt back exactly as it was.

## From media

**Image to Prompt** — open any image to describe as a prompt (needs a vision model, e.g. qwen3.5, gemma4).  
**Video to Prompt** — samples multiple frames from a clip and writes an image prompt from a video.  
**Extract from Image** — pulls the embedded prompt from a ComfyUI-generated PNG/JPEG/WebP.

You can also run **Image to Prompt** or **Video to Prompt** directly on any search result from Civitai or Genur.art, or just run an **Enhance** on the image prompt itself — click on/open a search result and use the button in its detail panel.

## Instruct edit

- Use the **✎** row above the toolbar to change your prompt in plain language — e.g. "change the lighting to golden hour" or "make her hair red". Press **Apply Edit** and the rewrite streams into the editor.
- The edit ripples coherently: changing a subject's age, species, or the season also updates related details.
- Chain edits together — each one builds on the last, and nothing is committed until you accept it with **Use this**. **Discard** puts the prompt back the way it was.
- Later instructions can refer to earlier ones ("dial that back", "warmer than that") because the whole direction thread goes to the model. The **steps** chip beside the ✎ row opens the thread.
- **☆ Save sequence** keeps a chain of edits as a reusable recipe — replay it on any other prompt and it runs step by step.

> Tip: **↶** (Ctrl+Z) steps back one instruct edit at a time, so you can walk a chain backwards without discarding all of it.

## Editor tools

**Tabs** — up to 10 prompts side by side, saved with your workflow.  
**File ▾** — save to Favorites/Snippets, clear, import/export text.  
**Undo/Redo** — Ctrl+Z / Ctrl+Y; also recalls the prompt from before an AI result.  
**Find**, **Aa** (case/sort), **Clean** (strip markdown/weights), **Synonyms**, **Flag words** (weak words → replacements), **Wrap**.

**Collapsible layout** — the node is three columns and you choose how many are open. Click the tab on the **Transform** or **Library** divider to fold that column away, or drag its grip to resize. The divider above **Wireless targets** folds that block the same way. The node's minimum width tracks whatever is open, so collapsing both columns leaves a plain editor that takes almost no room on the canvas.

## Library

Search prompts from **Civitai** and **Genur.art** — type a term and scroll to load more. Image/video previews included.
- Click a result to open it, then **Use**, **Enhance**, **Variations**, **Save**, **Image to Prompt** on an image, or **Video to Prompt** on a video result.
- **Workflows** — search and load ComfyUI workflows from the results.
- **Favorites** / **Snippets** — your saved prompts and reusable fragments.
