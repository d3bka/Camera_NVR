"""Optional AI service: CLIP embeddings for natural-language search over camera snapshots.

Images: clip-ViT-B-32. Text: multilingual CLIP (Russian, Uzbek-latin partially, English, 50+ languages),
mapped into the same vector space. Runs on CPU.
"""
import io

from fastapi import FastAPI, File, UploadFile
from PIL import Image
from pydantic import BaseModel
from sentence_transformers import SentenceTransformer

app = FastAPI()
img_model = SentenceTransformer("clip-ViT-B-32", device="cpu")
txt_model = SentenceTransformer("sentence-transformers/clip-ViT-B-32-multilingual-v1", device="cpu")


class Text(BaseModel):
    text: str


@app.post("/embed/image")
async def embed_image(file: UploadFile = File(...)):
    img = Image.open(io.BytesIO(await file.read())).convert("RGB")
    v = img_model.encode(img, normalize_embeddings=True)
    return {"vector": v.tolist()}


@app.post("/embed/text")
async def embed_text(t: Text):
    v = txt_model.encode(t.text, normalize_embeddings=True)
    return {"vector": v.tolist()}


@app.get("/health")
async def health():
    return {"ok": True}
