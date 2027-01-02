/**
 * MiniMax H3 video prompts: the instructions for the vision model, and the code
 * that turns its answer into H3's exact prompt format.
 *
 * Follows MiniMax's own guides, docs/VIDEO_PROMPT_WRITING_GUIDE_base_en.md and
 * docs/VIDEO_PROMPT_WRITING_GUIDE_ref_en.md in the MiniMaxAI/MiniMax-H3
 * repository on Hugging Face. Everything in those formats that is fixed (the
 * first-frame line, section names and order, task label, tag spelling, cut
 * times) is written here rather than by the model, because small local models
 * get fixed wording almost right, and almost right is wrong.
 *
 * No DOM and no ComfyUI imports, so it can be run in plain Node.
 */

const SHARED_RULES = `WHO DECIDES WHAT
1. The user's text decides what happens. Every action, its order, the camera, the style, the sounds and the spoken words the user asks for appear in your prompt.
2. The pictures decide how things look: people, faces, hair, clothing, objects, place, light, colors. Describe what you really see. When the user's text asks for something different from a picture, follow the user.
3. You only work out the motion in between: small natural movements of the people and things that are already there, and the sounds they make.
Never add people, animals, objects, writing, spoken words, music, cuts or camera moves that neither the user nor a picture gives you. If the user's text is empty, write one simple, natural motion that fits the picture.

HOW TO DESCRIBE
- English, present tense, plain prose. Only what can be seen or heard. No moods, meanings or quality words.
- Tell it in order of time. Break each action into visible steps: what starts it, how it moves and where to, what it touches, how it ends, how cloth, hair, water or objects react.
- Never guess the name of a person in a picture. Say what they look like.
- Say which hand, which side, which direction, how fast. With several people, name each one by the same short description every time.
- Every movement must be physically possible and fit into the length of the video. A short video holds one or two actions.

SHOTS AND CAMERA
- Write one continuous [Shot 1] unless the user asks for a cut or for several shots. [Shot 1] has no time. Never write times inside a shot, only words such as "then" or "at the same time". Each later shot starts like this, with its own cut time: [Shot 2] At 00:03.000, the camera cuts to
- If the user names no camera movement, the camera holds a static shot.
- Write a requested camera movement as a sentence: type, then "with small amplitude" or "with large amplitude", then "at slow speed" or "at fast speed", then what it moves toward or reveals. Types: zooms in or out (lens only), pushes in, pulls out, pans left or right, trucks left or right (sideways), tilts up or down, pedestals up or down, arcs around, tracks, rolls, shakes slightly or strongly, POV.

SPEECH AND WRITING
- Only if the user gives spoken words: give each speaker an ID, (S1), then (S2), and keep it. Describe the voice at the first line. Put the exact words, unchanged and untranslated, in a d tag with their language: <d>[English] the exact words</d>
- The speaker is visible and moves the lips while speaking. Only if the user asks for a voice-over or a narrator, write "says in an off-screen voiceover" before the d tag and "while the lips remain completely closed" after it instead.
- Writing that is visible in the picture stays in "double quotes", exactly as it is written. Leave out writing that is too small to read for certain.

SOUND
- overall_soundscape: one to four sentences about ambience and the sounds of the movements in the video. No speech and no music here.
- non_diegetic_music: background music that only the audience hears. If the user asks for music, give instruments, tempo and how the volume changes. If the user does not ask for music, write exactly N/A
- Music, singing or a radio that the people in the scene can hear belongs in the shot description instead.`;

export const EPE_H3_I2V_RULES = `You write prompts for the MiniMax H3 video model. The user gives you one picture, which is the first frame of the video, and a text that says what should happen. Look at the picture carefully, then write the prompt.

${SHARED_RULES}

STARTING FROM THE FIRST FRAME
- The video opens on exactly this picture. Begin with the style you see (for example live-action or 2D-animated), the framing, and the people, objects and place of <Picture 1>, where they are and what they wear.
- Then let the action start from that exact pose and develop forward: first frame, start of the action, the action itself, its result.
- Faces, clothing, colors, objects and places stay the same unless the user changes them.
- Call the picture <Picture 1> once, in the first sentence.

FORMAT
Write exactly these three sections, in this order, each starting with its name and a colon:
integrated_multimodal_description: starts with [Shot 1]. 150 to 300 words.
overall_soundscape: as described above.
non_diegetic_music: as described above.

Output only these three sections. No title, no notes, no markdown.`;

export const EPE_H3_REF_RULES = `You write prompts for the MiniMax H3 video model. The user gives you numbered reference pictures and a text that says what should happen in the video. Look at every picture carefully, then write the prompt.

${SHARED_RULES}

USING THE REFERENCES
- The first picture is <Picture 1>, the second is <Picture 2>, and so on. Use every picture, and no number that does not exist.
- Turn what you take from the pictures into subjects: <Subject 1>, <Subject 2>. A subject is a person, an animal, an object, a piece of clothing, a place or a style. Take from each picture what the user asks for. If the user does not say, take its main subject, or the place if it shows only a place.
- Several pictures of the same person or thing are one subject. Name all of its pictures.
- The background of a picture of a person is not part of the video unless the user wants it. Without a place from the user or a picture, use a plain background that fits the action.
- Always write the tags with their angle brackets: <Subject 1>, never Subject 1. A tag keeps its meaning everywhere.
- A subject that speaks is written <Subject 1> (S1).

FORMAT
Write exactly these six sections, in this order, each starting with its name and a colon on its own line:

subject_definitions:
One line for each subject: the tag, "is", what it is, "in" and its picture tag, then its visible features, such as hair, face, clothing, material and colors.

summary:
Two or three sentences: who does what, and where. Use the subject tags.

retention_analysis:
One line for each subject: the tag, then (appears in [Shot 1]), a colon, one marker, a hyphen, and what is kept. Markers: fully_preserved when everything is kept, partially_preserved when the user changes something, attribute_transfer when a feature moves to somebody else, weak_reference when only the style or mood of it is kept.

detailed_description:
The first line is one sentence about the visual style and the light. It starts with: The target video is in
The second line starts with [Shot 1]. Write several sentences about each of these, in this order: the framing and the place; each subject, where it is, its pose and its features; every step of the action, with hands, faces, gaze and cloth; how the video ends. This is the longest section: 350 to 450 words.

overall_soundscape:
As described above.

non_diegetic_music:
As described above.

Output only these six sections. No title, no notes, no markdown.`;

const FIRST_FRAME_RULE =
  "<Picture 1> is the first frame of the video. Define it in subject_definitions on a line of its own, as the first frame of [Shot 1], " +
  "and begin [Shot 1] from it. Also define the people, objects and place you take from it as subjects.";

const I2V_SECTIONS = ["integrated_multimodal_description", "overall_soundscape", "non_diegetic_music"];
const REF_SECTIONS = ["subject_definitions", "summary", "retention_analysis", "detailed_description", "overall_soundscape", "non_diegetic_music"];
const MARKERS = /\b(fully_preserved|partially_preserved|attribute_transfer|weak_reference)\b/;

// The fixed first line of an H3 first-frame prompt.
const FIRST_FRAME_LINE =
  "For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.";

const num = (s) => String(Math.round(s * 100) / 100);

/** Seconds that ComfyUI's H3 nodes render for a `length` in frames: 24 fps, rounded up to 17k + 5. */
export function epeH3Seconds(frames) {
  let n = Math.max(5, Math.round(frames));
  while (n % 17 !== 5) n++;
  return n / 24;
}

const flat = (t) => t.replace(/[“”„]/g, '"').replace(/[‘’]/g, "'").replace(/\s+/g, " ");

// Quoted words that follow a verb of speaking: 'she says "Hi"' -> ["Hi"].
// Other quotes may be writing in the picture.
const SPEAKING = /\b(?:says?|saying|asks?|asking|answers?|repl(?:y|ies)|shouts?|shouting|yells?|whispers?|whispering|murmurs?|calls?|speaks?|screams?|sings?|singing|tells?|exclaims?|sagt|sagen|fragt|ruft|antwortet|fl\u00fcstert|schreit|singt)\b[^".!?]{0,60}"([^"]+)"/giu;
const spoken = (idea) => [...flat(idea || "").matchAll(SPEAKING)].map(m => m[1].trim());

/** The user half of the request. job: { kind: "i2v" | "ref", idea, pictures, firstFrame, seconds } */
export function epeH3Request(job) {
  const idea = (job.idea || "").trim();
  const many = job.pictures > 1;
  const lines = [
    job.kind === "i2v" ? "The attached picture is <Picture 1>, the first frame."
      : many ? `The ${job.pictures} attached pictures are <Picture 1> to <Picture ${job.pictures}>, in this order.`
      : "The attached picture is <Picture 1>.",
  ];
  if (job.kind === "ref" && job.firstFrame) lines.push(FIRST_FRAME_RULE);
  lines.push(`The video is ${num(job.seconds)} seconds long.`);
  lines.push("What should happen:\n\n" + (idea || "(nothing given, choose one simple natural motion)"));
  const said = spoken(idea);
  if (said.length) {
    lines.push("Spoken words. Put each line into the shot description in this form, after the speaker and the ID such as (S1), " +
      "and name the language in the square brackets:\n" + said.map(t => `<d>[ ] ${t}</d>`).join("\n"));
  }
  // Small models weight the end of the input most.
  lines.push(job.kind === "i2v"
    ? "Write the three sections now. Begin [Shot 1] with the visual style and the framing. Everything the user asks for must happen. Add nobody and nothing that is not in the picture or in the user's text."
    : "Write the six sections now, with 350 words or more in detailed_description. Everything the user asks for must happen. Use every picture. Add nobody and nothing that is not in the pictures or in the user's text.");
  return lines.join("\n\n");
}

/** The request for the one repeat, when the first answer broke the format. */
export function epeH3Repair(job, problems) {
  // Without the draft: shown their own text, small models copy it, mistakes included.
  return epeH3Request(job) + "\n\nAn earlier answer had these mistakes. Do not make them:\n- " + problems.join("\n- ");
}

// { name: text } for every known section heading, however it was decorated.
function splitSections(text, names) {
  const re = new RegExp("^[\\s#*_>`-]*(" + names.map(n => n.replace(/_/g, "[_ ]")).join("|") + ")[*_`]*[ \\t]*:[*_`]*", "gim");
  const out = {}, hits = [...text.matchAll(re)];
  hits.forEach((m, i) => {
    const name = m[1].toLowerCase().replace(/ /g, "_");
    const body = text.slice(m.index + m[0].length, i + 1 < hits.length ? hits[i + 1].index : undefined).trim();
    if (body && !out[name]) out[name] = body;
  });
  return { out, lead: text.slice(0, hits.length ? hits[0].index : undefined).trim() };
}

// One spelling for every tag. In reference prompts a bare "Subject 1" gets its brackets.
function fixTags(text, bare) {
  const cap = (k) => k[0].toUpperCase() + k.slice(1).toLowerCase();
  let out = text
    .replace(/<\s*(subject|picture|video|audio)[\s_]*(\d+)\s*>/gi, (_m, k, n) => `<${cap(k)} ${n}>`)
    .replace(/\[\s*shot\s*(\d+)\s*\]/gi, "[Shot $1]");
  // Models mix up <Subject 1> and the speaker ID (S1).
  if (bare) out = out.replace(/<S(\d+)>/g, "<Subject $1>").replace(/(?<![<\p{L}])(Subject|Picture) (\d+)(?![>\d])/gu, "<$1 $2>");
  return out.replace(/\*\*|`/g, "").replace(/> (?='s\b)/g, ">");
}

const clock = (s) => {
  const ms = Math.round(s * 1000);
  const p = (v, w) => String(v).padStart(w, "0");
  return `${p(Math.floor(ms / 60000), 2)}:${p(Math.floor(ms / 1000) % 60, 2)}.${p(ms % 1000, 3)}`;
};

// Numbers the shots and gives every later one a cut time H3 can read.
function fixShots(text, seconds, breaks) {
  // A cut that was written without its [Shot N].
  if (!/\[Shot 2\]/.test(text)) {
    let n = 1;
    text = text.replace(/(?:\bthen,?\s+)?\bthe (?:camera|shot|scene) (?:then )?(?:cuts|switches) to\b/gi,
      (m) => `[Shot ${++n}] ${m.replace(/^then,?\s+/i, "").replace(/^T/, "t")}`);
  }
  const marks = [];
  for (const m of text.matchAll(/\[Shot (\d+)\]/g)) {
    // "[Shot 1]" can also be mentioned inside a later shot.
    if (Number(m[1]) === marks.length + 1) marks.push({ at: m.index, end: m.index + m[0].length });
  }
  if (!marks.length) return { text: "[Shot 1] " + text, shots: 1 };
  const shots = marks.map((m, i) => {
    let body = text.slice(m.end, i + 1 < marks.length ? marks[i + 1].at : undefined).replace(/^[\s:,.-]+/, "");
    const t = /^(?:at\s+)?(?:(\d{1,2}):)?(\d{1,3}(?:\.\d+)?)(?:\s*(?:s|sec|seconds))?(?:\s*mark)?\s*,\s*/i.exec(body);
    if (t) body = body.slice(t[0].length);
    // Times belong to cuts only. Models also like to time the steps of an action.
    body = body.replace(/\bat (?:the )?\d{1,2}:\d{2}(?:\.\d+)?(?:[- ]seconds?)?(?: mark)?,?\s*/gi, (m) => m[0] === "A" ? "Then " : "then ");
    return { body: body.trim(), time: t ? Number(t[1] || 0) * 60 + Number(t[2]) : NaN };
  });
  shots[0].time = 0;
  const ok = shots.every((s, i) => !i || (s.time > shots[i - 1].time && s.time < seconds));
  const head = text.slice(0, marks[0].at).trim();
  const parts = shots.map((s, i) => i
    ? `[Shot ${i + 1}] At ${clock(ok ? s.time : Math.round(seconds * i / shots.length * 2) / 2)}, ${s.body}`
    : `[Shot 1] ${s.body[0] ? s.body[0].toUpperCase() + s.body.slice(1) : ""}`);
  return { text: [head, ...parts].filter(Boolean).join(breaks ? "\n" : " "), shots: shots.length, head };
}

const oneLine = (t) => t.replace(/\s*\n\s*/g, " ").trim();
// One entry per line, also when the model ran several together.
const lines = (t) => t.replace(/[;,]?\s+(?=<(?:Subject|Picture) \d+> (?:is|\())/g, "\n").split("\n").map(l => l.replace(/^[\s*•-]+/, "").trim()).filter(Boolean);
const uniq = (a) => [...new Set(a)];

/**
 * Turns a model's answer into a finished H3 prompt.
 * Returns { text, problems }. problems lists, as instructions to the model,
 * what code cannot put right.
 */
export function epeH3Finish(raw, job) {
  const ref = job.kind === "ref";
  const names = ref ? REF_SECTIONS : I2V_SECTIONS;
  const main = ref ? "detailed_description" : "integrated_multimodal_description";
  const { out: s, lead } = splitSections(fixTags(raw || "", ref), names);
  // The heading of the main part is the one models drop.
  if (!s[main] && /\[Shot 1\]/.test(lead)) s[main] = lead.slice(ref ? 0 : lead.indexOf("[Shot 1]"));
  const problems = [];
  const need = (n) => { if (!s[n]) problems.push(`The section ${n} is missing.`); };

  s.non_diegetic_music = oneLine(s.non_diegetic_music || "");
  if (!s.non_diegetic_music || /^(n\/?a|none|no (background |non-diegetic )?music)\b/i.test(s.non_diegetic_music)) s.non_diegetic_music = "N/A";
  need(main);
  need("overall_soundscape");
  if (s.overall_soundscape) s.overall_soundscape = oneLine(s.overall_soundscape);

  if (s[main]) {
    const body = ref ? s[main].split("\n").map(l => l.trim()).filter(Boolean).join("\n") : oneLine(s[main]);
    s[main] = fixShots(body, job.seconds, ref).text;
    if (ref && s[main].startsWith("[Shot 1]")) problems.push("detailed_description does not start with a sentence about the visual style before [Shot 1].");
    if (ref && s[main].split(/\s+/).length < 120) problems.push("detailed_description is much too short. Write at least 350 words: describe the framing, the place, each subject and every step of the action in more detail.");
    if (/<d>(?!\s*\[\p{L})/u.test(s[main])) problems.push("Inside every d tag, the language comes first in square brackets, for example [English].");
    // One line and no ID: there is only one speaker it can be.
    if (!/\(S\d/.test(s[main]) && (s[main].match(/<d>/g) || []).length === 1) s[main] = s[main].replace(/[\s.:,]*<d>/, " (S1): <d>");
    if (/<d>/.test(s[main]) && !/\(S\d/.test(s[main])) problems.push("The speaker has no ID. Write (S1) after the speaker.");
  }

  if (ref) {
    need("subject_definitions"); need("summary"); need("retention_analysis");
    const label = job.firstFrame ? "[keyframe completion + reference generation]" : "[reference generation]";
    if (s.summary) s.summary = label + " " + oneLine(s.summary).replace(/^(\[[a-z +-]*\]\s*)+/i, "");
    let defs = lines(s.subject_definitions || ""), kept = lines(s.retention_analysis || "");
    if (job.firstFrame && s.subject_definitions && !defs.some(l => l.startsWith("<Picture 1>"))) {
      defs.unshift("<Picture 1> is the first frame of [Shot 1].");
    }
    if (job.firstFrame && s.retention_analysis && !kept.some(l => l.startsWith("<Picture 1>"))) {
      kept.unshift("<Picture 1> ([Shot 1] first frame): fully_preserved - its composition, subjects and place open the video.");
    }
    const tags = (t) => uniq((t || "").match(/<Subject \d+>/g) || []);
    const defined = defs.map(l => (/^<Subject \d+>/.exec(l) || [])[0]).filter(Boolean);
    if (s.subject_definitions && !defined.length) problems.push("subject_definitions has no line that starts with a subject tag such as <Subject 1>.");
    const undef = tags([s.summary, s.retention_analysis, s[main]].join(" ")).filter(t => !defined.includes(t));
    if (defined.length && undef.length) problems.push(`${undef.join(", ")} is used but not defined in subject_definitions.`);
    const noLine = defined.filter(t => !kept.some(l => l.startsWith(t) && MARKERS.test(l)));
    if (s.retention_analysis && noLine.length) problems.push(`retention_analysis needs a line with a marker for ${noLine.join(", ")}.`);
    const unused = defined.filter(t => !(s[main] || "").includes(t));
    if (s[main] && unused.length) problems.push(`detailed_description never uses ${unused.join(", ")}.`);
    // "fully_preserved" on its own is only half of H3's line.
    kept = kept.map(l => l.replace(new RegExp(MARKERS.source + "[\\s.]*$"), "$1 - its features from subject_definitions are kept."));
    // Which shots a subject appears in is a fact about the finished text.
    const shots = (s[main] || "").split(/^(?=\[Shot \d+\])/m).filter(t => t.startsWith("[Shot"));
    kept = kept.map(l => {
      const tag = (/^<Subject \d+>/.exec(l) || [])[0];
      const at = tag ? shots.flatMap((t, i) => t.includes(tag) ? [`[Shot ${i + 1}]`] : []) : [];
      const mark = MARKERS.exec(l);
      return at.length && mark ? `${tag} (appears in ${at.join(", ")}): ${l.slice(mark.index)}` : l;
    });
    s.subject_definitions = defs.join("\n"); s.retention_analysis = kept.join("\n");
  }

  if (/voice-?over/i.test(s[main] || "") && !/voice|narrat|off-?screen|erz\u00e4hl|stimme/i.test(job.idea || "")) {
    problems.push("The user did not ask for a voice-over. The speaker is visible and moves the lips while speaking.");
  }
  // Full lines of speech belong to the main part only.
  for (const n of names) if (n !== main && s[n]) s[n] = s[n].replace(/<d>\s*(?:\[[^\]]*\])?\s*([\s\S]*?)<\/d>/g, '"$1"');

  const all = names.map(n => s[n] || "").join("\n");
  const seen = uniq([...all.matchAll(/<Picture (\d+)>/g)].map(m => Number(m[1])));
  const extra = seen.filter(n => n < 1 || n > job.pictures);
  if (extra.length) problems.push(`There is no <Picture ${extra.join(">, <Picture ")}>.`);
  if (ref) {
    const missed = Array.from({ length: job.pictures }, (_u, i) => i + 1).filter(n => !seen.includes(n));
    if (missed.length) problems.push(`<Picture ${missed.join(">, <Picture ")}> is not used.`);
  }
  if (/<(Video|Audio) \d+>/.test(all)) problems.push("There is no reference video and no reference audio. Remove those tags.");
  // Words the user put in quotes are speech or writing, and must survive exactly.
  for (const m of flat(job.idea || "").matchAll(/"([^"]{2,})"/g)) {
    const words = m[1].trim().replace(/[.,!?]+$/, "");
    if (!flat(all).includes(words)) problems.push(`These exact words are missing: "${m[1].trim()}"`);
  }

  const inTags = flat([...(s[main] || "").matchAll(/<d>([\s\S]*?)<\/d>/g)].map(m => m[1]).join(" "));
  for (const t of spoken(job.idea)) {
    if (s[main] && !inTags.includes(t.replace(/[.,!?]+$/, ""))) problems.push(`The spoken words must stand in a d tag: <d>[English] ${t}</d>, with the language they are in.`);
  }

  const text = names.filter(n => s[n]).map(n => n + (ref ? ":\n" : ": ") + s[n]).join("\n\n");
  // Without its main part it is not a prompt, and the editor says so.
  return { text: !s[main] ? "" : ref ? text : FIRST_FRAME_LINE + "\n\n" + text, problems };
}
