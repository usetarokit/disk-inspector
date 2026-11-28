"""Model family and kind guesses, mostly for models this PC does not have."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aimodels
import modelmap

# (source, name, expected family, expected kind)
REPOSITORIES = [
    # Language models
    ('Ollama', 'llama3.2:latest', 'Llama', 'llm'),
    ('Ollama', 'qwen3-coder:30b', 'Qwen', 'llm'),
    ('Ollama', 'deepseek-r1:8b', 'DeepSeek', 'llm'),
    ('Ollama', 'gpt-oss:20b', 'gpt-oss', 'llm'),
    ('Ollama', 'phi4-mini:latest', 'Phi', 'llm'),
    ('Ollama', 'devstral:24b', 'Mistral', 'llm'),
    ('Ollama', 'ministral-3:8b', 'Mistral', 'llm'),
    ('Ollama', 'llava:13b', 'LLaVA', 'llm'),
    ('Ollama', 'glm-4.7-flash:latest', 'GLM', 'llm'),
    ('Ollama', 'granite4:micro', 'Granite', 'llm'),
    ('Ollama', 'smollm2:1.7b', 'SmolLM', 'llm'),
    ('Ollama', 'command-r:35b', 'Command', 'llm'),
    ('Ollama', 'some-new-model:7b', '', 'llm'),
    ('Ollama', 'nomic-embed-text:latest', 'Nomic Embed', 'embed'),
    ('Ollama', 'mxbai-embed-large:latest', 'mxbai', 'embed'),
    ('Ollama', 'bge-m3:latest', 'BGE', 'embed'),
    ('Ollama', 'qwen3-embedding:4b', 'Qwen', 'embed'),
    ('LM Studio', 'lmstudio-community/DeepSeek-R1-Distill-Qwen-7B-GGUF', 'DeepSeek', 'llm'),
    ('LM Studio', 'bartowski/Llama-3.1-Nemotron-70B-GGUF', 'Nemotron', 'llm'),
    ('LM Studio', 'unsloth/MiniMax-M2-GGUF', 'MiniMax', 'llm'),
    ('Hugging Face', 'moonshotai/Kimi-K2-Instruct', 'Kimi', 'llm'),
    ('Hugging Face', 'openbmb/MiniCPM-V-4', 'MiniCPM', 'llm'),
    # Speech, sound and music
    ('Hugging Face', 'Qwen/Qwen3-ASR-1.7B', 'Qwen', 'asr'),
    ('Hugging Face', 'FunAudioLLM/SenseVoiceSmall', 'SenseVoice', 'asr'),
    ('Hugging Face', 'nvidia/parakeet-tdt-0.6b-v3', 'Parakeet', 'asr'),
    ('Hugging Face', 'hexgrad/Kokoro-82M', 'Kokoro', 'tts'),
    ('Hugging Face', 'coqui/XTTS-v2', 'XTTS', 'tts'),
    ('Hugging Face', 'SWivid/F5-TTS', 'F5-TTS', 'tts'),
    ('Hugging Face', 'ResembleAI/chatterbox', 'Chatterbox', 'tts'),
    ('Hugging Face', 'FunAudioLLM/CosyVoice2-0.5B', 'CosyVoice', 'tts'),
    ('Hugging Face', 'fishaudio/fish-speech-1.5', 'Fish Speech', 'tts'),
    ('Hugging Face', 'microsoft/VibeVoice-1.5B', 'VibeVoice', 'tts'),
    ('Hugging Face', 'suno/bark', 'Bark', 'tts'),
    ('Hugging Face', 'pyannote/speaker-diarization-3.1', 'pyannote', 'audio'),
    ('Hugging Face', 'ACE-Step/Ace-Step1.5', 'ACE-Step', 'music'),
    ('Hugging Face', 'facebook/musicgen-large', 'MusicGen', 'music'),
    ('Hugging Face', 'stabilityai/stable-audio-open-1.0', 'Stable Audio', 'music'),
    # Embeddings and vision
    ('Hugging Face', 'intfloat/multilingual-e5-large', 'E5', 'embed'),
    ('Hugging Face', 'jinaai/jina-reranker-v2-base-multilingual', 'Jina', 'embed'),
    ('Hugging Face', 'Alibaba-NLP/gte-large-en-v1.5', 'GTE', 'embed'),
    ('Hugging Face', 'google/siglip-so400m-patch14-384', 'SigLIP', 'vision'),
    ('Hugging Face', 'microsoft/Florence-2-large', 'Florence', 'vision'),
    ('Hugging Face', 'facebook/dinov2-large', 'DINO', 'vision'),
    ('Hugging Face', 'depth-anything/Depth-Anything-V2-Large', 'Depth Anything', 'vision'),
    ('Hugging Face', 'deepseek-ai/DeepSeek-OCR', 'DeepSeek', 'vision'),
    ('Hugging Face', 'briaai/RMBG-2.0', 'RMBG', 'face'),
    ('PyTorch Hub', 'sam_vit_h_4b8939.pth', 'SAM', 'face'),
    ('PyTorch Hub', 'RealESRGAN_x4plus.pth', 'Real-ESRGAN', 'upscale'),
    ('PyTorch Hub', 'resnet50-11ad3fa6.pth', '', 'other'),
    # Image, video and 3D
    ('Hugging Face', 'black-forest-labs/FLUX.1-Kontext-dev', 'FLUX', 'image'),
    ('Hugging Face', 'stabilityai/stable-diffusion-3.5-large', 'Stable Diffusion', 'image'),
    ('Hugging Face', 'HiDream-ai/HiDream-I1-Full', 'HiDream', 'image'),
    ('Hugging Face', 'Efficient-Large-Model/Sana_1600M', 'SANA', 'image'),
    ('Hugging Face', 'zai-org/GLM-Image', 'GLM-Image', 'image'),
    ('Hugging Face', 'FireRedTeam/FireRed-Image-Edit', 'FireRed-Image', 'image'),
    ('Hugging Face', 'zai-org/CogVideoX-5b', 'CogVideoX', 'video'),
    ('Hugging Face', 'genmo/mochi-1-preview', 'Mochi', 'video'),
    ('Hugging Face', 'Lightricks/LTX-2', 'LTX', 'video'),
    ('Hugging Face', 'tencent/Hunyuan3D-2.1', 'Hunyuan3D', 'model3d'),
    ('Hugging Face', 'microsoft/TRELLIS-image-large', 'TRELLIS', 'model3d'),
    ('Hugging Face', 'stabilityai/TripoSR', 'Tripo', 'model3d'),
]

# (path under a models folder, expected family, expected kind)
COMFY_FILES = [
    (r'checkpoints\v1-5-pruned-emaonly.safetensors', 'Stable Diffusion', 'image'),
    (r'checkpoints\ponyDiffusionV6XL.safetensors', 'SDXL', 'image'),
    (r'checkpoints\Illustrious-XL-v1.0.safetensors', 'SDXL', 'image'),
    (r'checkpoints\ace_step_v1_3.5b.safetensors', 'ACE-Step', 'music'),
    (r'checkpoints\svd_xt_1_1.safetensors', 'Stable Video Diffusion', 'video'),
    (r'checkpoints\ltx-video-2b-v0.9.safetensors', 'LTX', 'video'),
    (r'checkpoints\hunyuan3d-dit-v2_fp16.safetensors', 'Hunyuan3D', 'model3d'),
    (r'checkpoints\mysteryMix_v3.safetensors', '', 'image'),
    (r'diffusion_models\hidream_i1_dev_fp8.safetensors', 'HiDream', 'image'),
    (r'diffusion_models\hunyuan_video_t2v_720p_bf16.safetensors', 'HunyuanVideo', 'video'),
    (r'diffusion_models\seedvr2_ema_3b.safetensors', 'SeedVR', 'upscale'),
    (r'diffusers\kolors-unet.safetensors', 'Kolors', 'image'),
    (r'text_encoders\gemma_3_12B_it.safetensors', 'Gemma', 'text_encoder'),
    (r'upscale_models\4x-UltraSharp.pth', 'UltraSharp', 'upscale'),
    (r'frame_interpolation\rife49.pth', 'RIFE', 'upscale'),
    (r'ipadapter\ip-adapter-plus_sdxl_vit-h.safetensors', 'IP-Adapter', 'control'),
    (r'animatediff_models\mm_sd_v15_v2.ckpt', 'AnimateDiff', 'control'),
    (r'ESRGAN\foo_x4.pth', '', 'upscale'),
    (r'GFPGAN\GFPGANv1.4.pth', 'GFPGAN', 'face'),
    (r'ultralytics\bbox\face_yolov8m.pt', 'YOLO', 'face'),
    (r'sam2\sam2.1_hiera_large.safetensors', 'SAM', 'face'),
    (r'background_removal\birefnet.safetensors', 'BiRefNet', 'face'),
    (r'audio_encoders\wav2vec2_large.safetensors', 'wav2vec / HuBERT', 'audio'),
    (r'loras\my_character_v2.safetensors', '', 'lora'),
]


def model(source, name, path):
    return aimodels.Model(source, name, '', 1, 0, path)


class ModelMapTests(unittest.TestCase):
    def check(self, row, family, kind):
        with self.subTest(row.name):
            self.assertEqual((modelmap.family(row.name, row.path), modelmap.model_kind(row)), (family, kind))

    def test_repositories_and_runtimes(self):
        for source, name, family, kind in REPOSITORIES:
            self.check(model(source, name, 'C:\\cache\\' + name.replace('/', '--').replace(':', '-')), family, kind)

    def test_comfy_files(self):
        for relative, family, kind in COMFY_FILES:
            name = relative.rsplit('\\', 1)[-1]
            self.check(model('ComfyUI / SD', name, 'D:\\ComfyUI\\models\\' + relative), family, kind)

    def test_every_kind_has_a_label_and_rules_use_known_kinds(self):
        used = set(modelmap.FOLDER_KINDS.values()) | set(modelmap.FAMILY_KINDS.values()) - {''}
        self.assertLessEqual(used, set(modelmap.KINDS))
        for code in modelmap.KINDS:
            self.assertNotIn('MISSING', modelmap.kind_label(code))


if __name__ == '__main__':
    unittest.main()
