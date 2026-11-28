"""What each local model is: its kind (what it does) and its family (which model it comes from).

Both are guesses from folder and file names; no weights are opened. Codes are stable and
language-independent, family names are product names and stay untranslated.
"""

import re
from pathlib import PureWindowsPath

import charts
from i18n import t

# Order fixes each kind's tile colour.
KINDS = ('image', 'video', 'llm', 'text_encoder', 'lora', 'vae', 'control', 'upscale', 'face',
         'asr', 'tts', 'audio', 'embed', 'vision', 'dataset', 'music', 'model3d', 'other')
OTHER_COLOR = '#9a90a6'
MAX_TILES = 24  # larger groups of tiles are folded into one "other" tile

# Folder names from ComfyUI's folder_paths.py, plus the common custom-node and A1111 / Forge ones (lower case).
GENERATOR_FOLDERS = ('checkpoints', 'diffusion_models', 'unet', 'diffusers', 'stable-diffusion', 'stablediffusion',
                     'diffusiondb')
FOLDER_KINDS = {
    'loras': 'lora', 'lora': 'lora', 'lycoris': 'lora', 'hypernetworks': 'lora', 'embeddings': 'lora',
    'animatediff_motion_lora': 'lora',
    'vae': 'vae', 'vae_approx': 'vae',
    'clip': 'text_encoder', 'text_encoders': 'text_encoder', 'text_encoder': 'text_encoder',
    'controlnet': 'control', 'model_patches': 'control', 'ipadapter': 'control', 'style_models': 'control',
    'pulid': 'control', 'photomaker': 'control', 'gligen': 'control', 'animatediff_models': 'control',
    'instantid': 'control',
    'upscale_models': 'upscale', 'latent_upscale_models': 'upscale', 'frame_interpolation': 'upscale',
    'esrgan': 'upscale', 'realesrgan': 'upscale', 'swinir': 'upscale',
    'insightface': 'face', 'facerestore_models': 'face', 'facedetection': 'face', 'sams': 'face',
    'sam2': 'face', 'sam3': 'face', 'ultralytics': 'face', 'detection': 'face', 'background_removal': 'face',
    'rmbg': 'face', 'adetailer': 'face', 'gfpgan': 'face', 'codeformer': 'face',
    'clip_vision': 'vision', 'classifiers': 'vision', 'geometry_estimation': 'vision', 'optical_flow': 'vision',
    'depthanything': 'vision',
    'audio_encoders': 'audio', 'tts': 'tts', 'llm': 'llm',
}

# (family, usual kind, pattern on the lower-cased name). First match wins, so a more specific name
# must come before any name it contains. An empty kind means the family alone does not say.
FAMILY_RULES = (
    # Names that contain another family's name.
    ('Z-Image', 'image', r'z[ ._-]?image'),
    ('Qwen3-TTS', 'tts', r'qwen[0-9.]*[ ._-]?tts'),
    ('Qwen-Image', 'image', r'qwen[ ._-]?image'),
    ('DeepSeek', 'llm', r'deepseek'),  # also before its "Distill-Qwen" and "Distill-Llama" releases
    ('Nemotron', 'llm', r'nemotron'),
    ('LLaVA', 'llm', r'llava'),
    ('E5', 'embed', r'(?<![a-z0-9])e5[ ._-](small|base|large|mistral)'),
    ('Qwen', 'llm', r'qwen'),
    # MiniMax makes video, music and language models.
    ('MiniMax Music', 'music', r'minimax[ ._-]?music'),
    ('MiniMax H3', 'video', r'minimax[ ._-]?h3|max[ ._-]?h3(?![0-9])'),
    ('MiniMax', 'llm', r'minimax'),
    # Add-ons that name the model they are built for.
    ('PuLID', 'control', r'pulid'),
    ('InstantID', 'control', r'instantid'),
    ('IP-Adapter', 'control', r'ip[ ._-]?adapter'),
    ('AnimateDiff', 'control', r'animatediff|^mm_sdx?l?_|^v3_sd15_mm'),
    # Video.
    ('Wan', 'video', r'(?<![a-z])wan[ ._-]?([0-9]|video)'),
    ('LTX', 'video', r'(?<![a-z])ltx'),
    ('HunyuanVideo', 'video', r'hunyuan[ ._-]?video'),
    ('CogVideoX', 'video', r'cogvideo'),
    ('Mochi', 'video', r'mochi[ ._-]?1|genmo'),
    ('Stable Video Diffusion', 'video', r'stable[ ._-]?video|^svd[ ._-]'),
    ('Cosmos', 'video', r'(?<![a-z])cosmos'),
    # 3D.
    ('Hunyuan3D', 'model3d', r'hunyuan[ ._-]?3d'),
    ('TRELLIS', 'model3d', r'trellis'),
    ('Tripo', 'model3d', r'tripo(sr|sg|splat)'),
    ('Stable Zero123 / SV3D', 'model3d', r'zero123|(?<![a-z])sv3d'),
    # Image.
    ('HunyuanImage', 'image', r'hunyuan[ ._-]?(image|dit)'),
    ('Hunyuan', '', r'hunyuan'),
    ('Chroma', 'image', r'chroma[ ._-]?([0-9]|radiance)'),
    ('FLUX', 'image', r'flux|(?<![a-z0-9])f1d(?![a-z0-9])|^ae\.(safetensors|sft)$'),
    ('Krea 2', 'image', r'krea[ ._-]?2(?![0-9])'),
    ('HiDream', 'image', r'hidream'),
    ('AuraFlow', 'image', r'aura[ ._-]?flow'),
    ('PixArt', 'image', r'pixart'),
    ('SANA', 'image', r'(?<![a-z])sana(?![a-z])'),
    ('Kolors', 'image', r'kolors'),
    ('Lumina', 'image', r'lumina'),
    ('OmniGen', 'image', r'omnigen'),
    ('ERNIE-Image', 'image', r'ernie[ ._-]?image'),
    ('LongCat-Image', 'image', r'longcat[ ._-]?image'),
    ('GLM-Image', 'image', r'glm[ ._-]?image'),
    ('FireRed-Image', 'image', r'firered[ ._-]?image'),
    ('Ideogram', 'image', r'ideogram'),
    ('Kandinsky', '', r'kandinsky'),
    ('Stable Cascade', 'image', r'stable[ ._-]?cascade'),
    ('SDXL', 'image', r'sd[ ._-]?xl|juggernaut[ ._-]?xl|pony[ ._-]?(diffusion|xl|realism)|illustrious|noobai|animagine'),
    # Music and sound.
    ('Stable Audio', 'music', r'stable[ ._-]?audio'),
    ('ACE-Step', 'music', r'ace[ ._-]?step'),
    ('MusicGen', 'music', r'musicgen|audiocraft'),
    ('YuE', 'music', r'(?<![a-z])yue[ ._-]?(2|s1)(?![0-9])'),
    ('DiffRhythm', 'music', r'diffrhythm'),
    ('MMAudio', 'music', r'mmaudio'),
    ('Stable Diffusion', 'image',
     r'stable[ ._-]?diffusion|(?<![a-z])sd[ ._-]?[123](?![0-9])|v1-5|(?<![a-z])sd15(?![0-9])'),
    # Speech and audio.
    ('Whisper', 'asr', r'whisper'),
    ('SenseVoice', 'asr', r'sensevoice'),
    ('Paraformer', 'asr', r'paraformer'),
    ('Parakeet', 'asr', r'parakeet'),
    ('Moonshine', 'asr', r'moonshine'),
    ('Voxtral', 'asr', r'voxtral'),
    ('Kokoro', 'tts', r'kokoro'),
    ('XTTS', 'tts', r'xtts'),
    ('F5-TTS', 'tts', r'f5[ ._-]?tts'),
    ('Chatterbox', 'tts', r'chatterbox'),
    ('CosyVoice', 'tts', r'cosyvoice'),
    ('Fish Speech', 'tts', r'fish[ ._-]?(speech|audio)|openaudio'),
    ('IndexTTS', 'tts', r'index[ ._-]?tts'),
    ('GPT-SoVITS', 'tts', r'sovits'),
    ('VibeVoice', 'tts', r'vibevoice'),
    ('Orpheus', 'tts', r'orpheus'),
    ('ChatTTS', 'tts', r'chattts'),
    ('Bark', 'tts', r'^(suno/)?bark(?![a-z])'),
    ('Piper', 'tts', r'(?<![a-z])piper(?![a-z])'),
    ('MeloTTS', 'tts', r'melotts'),
    ('Parler-TTS', 'tts', r'parler'),
    ('Demucs', 'audio', r'demucs|^955717e8-8726e21a'),
    ('Silero', 'audio', r'silero'),
    ('pyannote', 'audio', r'pyannote'),
    ('wav2vec / HuBERT', 'audio', r'wav2vec|hubert'),
    ('FireRed', 'asr', r'firered'),
    # Embeddings and rerankers.
    ('Sentence-Transformers', 'embed', r'sentence-transformers|minilm|(?<![a-z])mpnet'),
    ('BGE', 'embed', r'(?<![a-z])bge(?![a-z])'),
    ('Nomic Embed', 'embed', r'nomic[ ._-]?(embed|ai/)'),
    ('mxbai', 'embed', r'mxbai'),
    ('GTE', 'embed', r'(?<![a-z])gte[ ._-]'),
    ('Jina', 'embed', r'(?<![a-z])jina'),
    ('Arctic Embed', 'embed', r'arctic[ ._-]?embed'),
    # Language models.
    ('Gemma', 'llm', r'gemma'),
    ('Llama', 'llm', r'(?<!o)llama'),
    ('Mistral', 'llm', r'mistral|mixtral|ministral|devstral|magistral|codestral|pixtral'),
    ('Phi', 'llm', r'(?<![a-z])phi[ ._-]?[0-9]'),
    ('gpt-oss', 'llm', r'gpt[ ._-]?oss'),
    ('GLM', 'llm', r'(?<![a-z])(chat)?glm[ ._-]?([0-9]|ocr|asr|tts)'),
    ('Kimi', 'llm', r'(?<![a-z])kimi(?![a-z])'),
    ('MiniCPM', 'llm', r'minicpm'),
    ('SmolLM', 'llm', r'smol(lm|vlm)'),
    ('Granite', 'llm', r'granite'),
    ('Command', 'llm', r'command[ ._-]?[ar](?![a-z])|c4ai'),
    ('Intern', 'llm', r'intern(lm|vl)'),
    ('StarCoder', 'llm', r'starcoder'),
    ('Falcon', 'llm', r'(?<![a-z])falcon'),
    ('OLMo', 'llm', r'(?<![a-z])olmo'),
    ('LFM', 'llm', r'(?<![a-z])lfm[ ._-]?[0-9]'),
    ('ERNIE', 'llm', r'(?<![a-z])ernie'),
    ('Yi', 'llm', r'(?<![a-z])yi-[0-9]'),
    # Vision, detection and restoration.
    ('SigLIP', 'vision', r'siglip'),
    ('CLIP', 'vision', r'(?<![a-z])clip(?![a-z])'),
    ('Florence', 'vision', r'florence'),
    ('Depth Anything', 'vision', r'depth[ ._-]?anything'),
    ('MoGe', 'vision', r'(?<![a-z])moge(?![a-z])'),
    ('Grounding DINO', 'face', r'grounding[ ._-]?dino'),
    ('DINO', 'vision', r'dino[ ._-]?v[23]'),
    ('SAM', 'face', r'(?<![a-z])sam([23](\.[0-9])?)?[ ._-]'),
    ('YOLO', 'face', r'yolo'),
    ('RT-DETR', 'face', r'rt[ ._-]?detr'),
    ('BiRefNet', 'face', r'birefnet'),
    ('RMBG', 'face', r'(?<![a-z])rmbg'),
    ('GFPGAN', 'face', r'gfpgan'),
    ('CodeFormer', 'face', r'codeformer'),
    ('InsightFace', 'face', r'insightface|antelopev2|buffalo_|inswapper'),
    ('Real-ESRGAN', 'upscale', r'real[ ._-]?esrgan'),
    ('ESRGAN', 'upscale', r'esrgan'),
    ('UltraSharp', 'upscale', r'ultrasharp'),
    ('SwinIR', 'upscale', r'swinir'),
    ('SUPIR', 'upscale', r'supir'),
    ('SeedVR', 'upscale', r'seedvr'),
    ('RIFE', 'upscale', r'(?<![a-z])rife[ ._-]?[0-9]'),
    # Text encoder.
    ('T5', 'text_encoder', r't5[ ._-]?xxl|umt5|byt5|(?<![a-z])t5(?![a-z0-9])'),
)
FAMILY_KINDS = {label: kind for label, kind, _ in FAMILY_RULES}
# A word in the name that says what this release does, whatever its family usually does.
TASK_WORDS = (
    ('embed', r'embed|rerank'),
    ('asr', r'(?<![a-z])asr(?![a-z])'),
    ('tts', r'tts(?![a-z])'),
    ('vision', r'(?<![a-z])ocr(?![a-z])'),
)
# Kinds a file in checkpoints / diffusion_models can be other than an image generator.
GENERATOR_KINDS = ('video', 'music', 'model3d', 'upscale', 'tts', 'audio')
FIRERED_KINDS = (('asr', 'asr'), ('lid', 'asr'), ('vad', 'audio'), ('punc', 'asr'), ('tts', 'tts'))


def folders(path):
    return [part.lower() for part in PureWindowsPath(path).parts[:-1]]


def folder_kind(path):
    """(kind, is_generator_folder) from the deepest ComfyUI category folder in the path."""
    for part in reversed(folders(path)):
        if part in GENERATOR_FOLDERS:
            return '', True
        if part in FOLDER_KINDS:
            return FOLDER_KINDS[part], False
    return '', False


def family(name, path=''):
    """The model family named by the file or repository, or '' when the name does not say."""
    text = name.lower()
    found = next((label for label, _, pattern in FAMILY_RULES if re.search(pattern, text)), '')
    if not found and 'insightface' in folders(path):
        return 'InsightFace'
    if found == 'Qwen' and not _task(text):
        kind, generator = folder_kind(path)
        if generator or kind in ('lora', 'control'):
            return 'Qwen-Image'  # Qwen weights used for generation are Qwen-Image finetunes.
    return found


def _task(text):
    return next((kind for kind, pattern in TASK_WORDS if re.search(pattern, text)), '')


def _kind_from_name(name, found):
    """Kind the name and family point to, or '' when neither says."""
    lower = name.lower()
    if found == 'FireRed':
        return next((kind for token, kind in FIRERED_KINDS if token in lower), 'asr')
    usual = FAMILY_KINDS.get(found, '')
    # Only a language or unrecognised release is redirected by a task word: "Qwen3-ASR", not an image model.
    return (_task(lower) or usual) if usual in ('llm', '') else usual


def comfy_kind(name, path):
    """Kind of a file inside a ComfyUI / Stable Diffusion model folder: its folder decides."""
    kind, generator = folder_kind(path)
    if kind:
        return kind
    found = _kind_from_name(name, family(name, path))
    if generator:
        return found if found in GENERATOR_KINDS else 'image'
    if 'lora' in name.lower():
        return 'lora'
    return found or 'other'


def is_comfy(model):
    return model.source.startswith('ComfyUI')


def model_kind(model):
    """Kind of one row of the AI model inventory."""
    if is_comfy(model):
        return comfy_kind(model.name, model.path)
    if model.source == 'Hugging Face' and PureWindowsPath(model.path).name.startswith('datasets--'):
        return 'dataset'
    kind = _kind_from_name(model.name, family(model.name, model.path))
    if model.source in ('Ollama', 'LM Studio'):
        # These run language models unless the name clearly says otherwise (nomic-embed-text, for one).
        return kind if kind in ('embed', 'asr', 'tts', 'image') else 'llm'
    return kind or 'other'


def map_height(widget):
    """Treemap height in 96-DPI units that still leaves the list below it usable."""
    units = widget.winfo_toplevel().winfo_height() / charts.px(widget, 1000) * 1000
    return 110 if units < 640 else 150 if units < 820 else 220


def kind_label(code):
    return t(f'kind.{code}')


def family_label(code):
    return code or t('kind.family_unknown')


def color_for(mode, code, ordered):
    """A kind keeps its colour whatever is filtered; other groupings colour by rank."""
    if mode == 'kind':
        return OTHER_COLOR if code == 'other' else charts.PALETTE[KINDS.index(code) % len(charts.PALETTE)]
    if not code:
        return OTHER_COLOR
    return charts.PALETTE[ordered.index(code) % len(charts.PALETTE)]


def group_tiles(mode, entries, label_of, pretty):
    """One tile per group. entries: (group_code, name, size, key); keys of tiles are ('group', code)."""
    groups = {}
    for code, name, size, _ in entries:
        groups.setdefault(code, []).append((size, name))
    ordered = sorted(groups, key=lambda code: sum(size for size, _ in groups[code]), reverse=True)
    total = sum(size for _, _, size, _ in entries)
    tiles = []
    for code in ordered:
        size = sum(item for item, _ in groups[code])
        pct = size / total * 100 if total else 0.0
        members = sorted(groups[code], reverse=True)
        names = '\n'.join(f'{pretty(item):>10}  {name}' for item, name in members[:8])
        if len(members) > 8:
            names += '\n' + t('kind.tip_more', count=len(members) - 8)
        label = label_of(code)
        tiles.append({
            'key': ('group', code), 'label': label, 'value': size, 'color': color_for(mode, code, ordered),
            'subtitle': f'{pretty(size)} · {pct:.1f}%',
            'caption': t('kind.count', count=len(members)),
            'tooltip': t('kind.group_tip', label=label, size=pretty(size), count=len(members), pct=pct) + '\n' + names,
        })
    return tiles


def model_tiles(entries, color, pretty):
    """One tile per model inside a chosen group; keys of tiles are ('model', key)."""
    ranked = sorted(entries, key=lambda entry: entry[2], reverse=True)
    total = sum(entry[2] for entry in ranked)
    tiles = []
    for _, name, size, key in ranked[:MAX_TILES]:
        pct = size / total * 100 if total else 0.0
        tiles.append({
            'key': ('model', key), 'label': name, 'value': size, 'color': color,
            'subtitle': f'{pretty(size)} · {pct:.1f}%',
            'tooltip': t('kind.model_tip', name=name, size=pretty(size), pct=pct),
        })
    rest = ranked[MAX_TILES:]
    if rest:
        size = sum(entry[2] for entry in rest)
        tiles.append({'key': None, 'label': t('kind.rest', count=len(rest)), 'value': size,
                      'color': OTHER_COLOR, 'subtitle': pretty(size)})
    return tiles
