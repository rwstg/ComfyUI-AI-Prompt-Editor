# EPE — In-App Help

## Contents

- [Quick start](#quick-start)
- [Wireless targets](#wireless-targets)
- [Transform](#transform)
- [H3 video prompts](#h3-video-prompts)
- [From media](#from-media)
- [Instruct edit](#instruct-edit)
- [Editor tools](#editor-tools)
- [Library](#library)

## Quick start

**1.** Open **⚙ AI Setup** (title bar) and pick your Ollama model.  
**2.** Under **Wireless targets**, click **+ Add target** and select your CLIP Text Encode node(s).  
**3.** Write your prompt in the editor, or just a few keywords.  
**4.** In the right panel's **Enhance** tab, press **Enhance** to make a prompt more precise, or **Create Prompt** to build one from keywords.  
**5.** Queue your workflow — the prompt is injected into your targets automatically.

> Tip: Enhance adds nothing new to the scene. If you want something in the picture, name it in the prompt first.

## Wireless targets

Wireless targets send your prompt into text widgets elsewhere in the workflow — no wires needed.
- Click **+ Add target** and pick a node (e.g. CLIP Text Encode, Text Widget). On every queue, the current prompt is injected into all targets automatically based on the selected tab.
- The badge by the title shows how many targets are active.
- Prefer to wire it yourself? Use EPE as a prompt editor only — skip targets, then copy the prompt and paste it into your node manually.

## Transform

These buttons are in the **Enhance** tab of the right panel.  
**Enhance** — rewrites the current tab's prompt for MOSS-Image. It adds detail to the people and things you named, above all poses, hands and who touches what, and is told not to add new people, objects or background items.  
**Create Prompt** — turns a few keywords into a complete prompt. It may choose a setting, framing and light where you gave none.  
**Fill [Brackets]** — write an instruction in square brackets inside your prompt, e.g. "[describe the house in detail]". Each bracket is replaced with matching text; everything outside the brackets stays exactly as it is.  
**Variations** — 3 alternative takes in different styles. Find it under **Options ▾** on a result, and on saved prompts.

> Tip: results appear in the editor for review — keep one with **Use this**, add it to what you had with **Append**, or reject it with **Discard**, which puts your prompt back exactly as it was.

## H3 video prompts

Put your images into the **H3** tab and write in the editor what should happen, e.g. "she waves, then turns to the window. Slow push in." Then press one of these in the **Enhance** tab:  
**Image to Video Prompt** — for H3's first-frame model. Uses the first frame.  
**Ref to Video Prompt** — for H3's reference model. Uses the Ref images, numbered from left to right. Tick **Ref to Video also gets the first frame** only if your workflow sends the first frame to the reference node too.  
The AI looks at the images and writes the prompt in the format of MiniMax's prompt guide. Put spoken words and visible writing in "double quotes"; they are kept word for word. Background music is added only if you ask for it. With an empty editor you get one simple motion.

> Tip: this needs a model that can see images, such as qwen3.5:9b. Choose it under **⚙ AI Setup → Vision model**; your other model stays in use for everything else.

## From media

Also in the **Enhance** tab of the right panel.  
**Image to Prompt** — open any image to describe as a prompt (needs a vision model, e.g. qwen3.5, gemma4).  
**Video to Prompt** — samples multiple frames from a clip and writes an image prompt from a video.  
**Extract from Image** — pulls the embedded prompt from a ComfyUI-generated PNG/JPEG/WebP.

## Instruct edit

- Use the **✎** row above the toolbar to change your prompt in plain language — e.g. "change the lighting to golden hour" or "make her hair red". Press **Apply Edit** and the rewrite streams into the editor.
- The edit ripples coherently: changing a subject's age, species, or the season also updates related details.
- Chain edits together — each one builds on the last, and nothing is committed until you accept it with **Use this**. **Discard** puts the prompt back the way it was.
- Later instructions can refer to earlier ones ("dial that back", "warmer than that") because the whole direction thread goes to the model. The **steps** chip beside the ✎ row opens the thread.
- **☆ Save sequence** keeps a chain of edits as a reusable recipe — replay it on any other prompt and it runs step by step.

> Tip: **↶** (Ctrl+Z) steps back one instruct edit at a time, so you can walk a chain backwards without discarding all of it.

## Editor tools

**Tabs** — up to 10 prompts side by side, saved with your workflow. Double-click a tab to rename it (10 characters); clear the name to go back to the number.  
**File ▾** — save to Favorites/Snippets, clear, import/export text.  
**Undo/Redo** — Ctrl+Z / Ctrl+Y; also recalls the prompt from before an AI result.  
**Find**, **Aa** (case/sort), **Clean** (strip markdown/weights), **Synonyms**, **Flag words** (weak words → replacements), **Wrap**.

**Collapsible layout** — click the tab on the divider beside the right panel to fold the panel away, or drag its grip to resize. The divider above **Wireless targets** folds that block the same way. The node's minimum width tracks whatever is open, so collapsing the panel leaves a plain editor that takes almost no room on the canvas.

## Library

Your saved prompts and fragments, kept in this browser.
- **Boxes** — bounding boxes for each prompt tab, with their own texts and LoRAs. Needs ComfyUI-Stagehand. Run sends the boxes and picture size of the current tab to the Stagehand node; its other settings stay as they are. Widen the panel for a larger canvas.
- **H3** — a first frame and up to three reference images for each prompt tab, for MiniMax H3 video. **+** uploads an image (or drop a file on the slot), the disk icon picks one you already uploaded. Under **Send on Run to**, choose the Load Image node for each slot once. Run then sends the images of the current tab; a Load Image node whose slot is empty in this tab is left out of the run. Above the images, set the **video size** and the **length** in seconds for this tab; left alone, the values in the H3 node count.
- **Names** — when a box text starts with a capitalized word, such as "Paul, a carpenter", that name is underlined in the prompt of the same tab, in the color of the box.
- **Replace** — swap a name for another in the prompt and the box texts, in the current tab or in all tabs. Whole words only, upper and lower case must match.
- **Favorites** — whole prompts. Click a card to load it into the editor.
- **Snippets** — reusable fragments. Click a card to insert it at the cursor.
- **Instruct Edit** — the live direction thread for this prompt, and your saved sequences.
