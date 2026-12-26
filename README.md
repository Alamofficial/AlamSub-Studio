# AlamSub Studio

**Extract burned-in Chinese subtitles from video and edit them before exporting an SRT.** The Windows interface lets you draw a box around one line of dialogue, run OCR locally, and jump back to the frame behind a questionable result.

## From video to subtitles

1. Open a video with **Ctrl+O**. Seek to a frame with a full line of text and move the crop rectangle around the subtitles.
2. Press **Ctrl+Enter** to scan. Fast reads up to 15 frames per second, Balanced up to 24, and Precision up to 30. Use Precision for brief lines.
3. Filter flagged cues and check them against the original frames. Correct the text or timing and export a UTF-8 SRT with **Ctrl+S**. **Esc** cancels a scan.

Repeated readings are merged into timed cues. The confidence flags help prioritize review. Stylized text, moving captions, and overlapping graphics can still lead to missed or misread lines. This is an OCR tool. It keeps the original language.

## Build from source

Use Windows 10 or 11 x64 with .NET Framework 4.8 and 64-bit Python 3.14. From the repository folder in PowerShell, run

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\Build.cmd
.\.venv\Scripts\python.exe -B test_engine.py
```

The tests use synthetic cues and run without video, models or GPU access. For a full scan, supply these files locally before starting `AlamSub.exe`.

| Path | Source |
| --- | --- |
| `ffmpeg.exe` | A Windows build of [FFmpeg](https://ffmpeg.org/download.html) next to `engine.py`. |
| `models/ch_PP-OCRv3_det_infer.onnx` | Chinese PP-OCRv3 text detector from [RapidOCR](https://github.com/RapidAI/RapidOCR). |
| `models/ch_PP-OCRv3_rec_infer.onnx` | Matching Chinese recognition model with the character dictionary in its ONNX metadata. |

Keep `Studio.xaml` beside the executable. Windows OCR is an optional second reader and needs the Chinese OCR language component. CPU mode works without GPU acceleration. DirectML and hardware decoding depend on the adapter, driver and video codec.

## Source map

- `Studio.cs` and `Studio.xaml` implement the WPF preview, crop selection and editable cue list.
- `engine.py` handles video sampling, timing, cue merging and SRT writing. Cancellation leaves an existing export intact.
- `recognize.py`, `gpu_adapters.py` and `gpu_worker.py` handle recognition and optional DirectML inference. `Ocr.cs` bridges Windows OCR.

Model weights, runtimes, videos and generated subtitles stay outside the repository. The OCR models originate from [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR).
