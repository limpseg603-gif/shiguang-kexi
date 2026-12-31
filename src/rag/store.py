"""
RAG 向量存储 — ChromaDB 管理 + 中文语义 Embedding

## 嵌入后端（2026-11-09 重做）

| 顺序 | 后端 | 维度 | 说明 |
|---|---|---|---|
| 1 | **bge-small-zh-v1.5（ONNX）** | 512 | 项目内 `data/models/`，离线可跑，真语义 |
| 2 | 离线字符 n-gram 哈希 | 768 | 兜底，**词面重叠不是语义**，日志会明说 |

为什么走 ONNX 而不是 sentence-transformers：
本机没有 torch，装它约 2GB；更要紧的是项目里踩过「uvicorn 进程内导入 torch
触发 C10 dispatcher 段错误、try/except 捕获不到、进程直接崩」。
onnxruntime + tokenizers 两个轻依赖即可，模型 95MB 随仓库走。

## ⚠️ 换模型必须重建索引

不同后端维度不同（512 vs 768），旧向量一条都不能混用。所以 collection 的
metadata 里记着 `embedding_model` / `dimension`，`ensure_index()` 发现对不上就
**删库重建**（重建源是 `src.rag.corpus.build_cards()`，数据来自知识图谱，不编造）。
"""

from __future__ import annotations
import os

# 防御 OpenMP 重复初始化导致的段错误（chromadb/onnxruntime 与 torch 各自捆绑 libiomp5md）
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from pathlib import Path
from typing import Optional

import chromadb
from chromadb.config import Settings as ChromaSettings
from loguru import logger

from src.config import settings

#: 项目内 ONNX 模型目录（随仓库走，离线可跑）。可用 KEXI_EMBED_MODEL_DIR 覆盖。
ONNX_MODEL_DIR = Path(
    os.environ.get("KEXI_EMBED_MODEL_DIR")
    or (Path(__file__).resolve().parent.parent.parent / "data" / "models" / "bge-small-zh-v1.5")
)

#: 「这份模型能跑」的最小文件集（与 scripts/fetch_embed_model.py 的 MANIFEST 对齐）
ONNX_REQUIRED = ("config.json", "tokenizer.json", "onnx/model.onnx")

# ModelScope 本地缓存路径（跨平台，历史路径，仍作第二候选）
MODELSCOPE_MODEL_PATH = (
    Path.home()
    / ".cache"
    / "modelscope"
    / "models"
    / "iic--nlp_corom_sentence-embedding_chinese-base"
    / "snapshots"
    / "master"
)


class OfflineHashingEmbedding:
    """
    离线降级嵌入 —— 无网络/无模型时的兜底。

    字符级 1~3-gram 哈希到固定维度（默认 768），确定性、纯 Python 实现
    （仅依赖 hashlib，不触碰 torch/sentence_transformers），保证 ChromaDB
    检索链路在离线环境也能运行而不崩溃。检索质量为词面重叠，非语义。
    """

    def __init__(self, dim: int = 768):
        self.dim = dim

    def _embed(self, texts: list[str]) -> list[list[float]]:
        import hashlib

        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.dim
            text = text or ""
            for i in range(len(text)):
                for n in (1, 2, 3):
                    if i + n <= len(text):
                        gram = text[i : i + n]
                        h = int(hashlib.md5(gram.encode("utf-8")).hexdigest(), 16)
                        vec[h % self.dim] += 1.0
            norm = sum(v * v for v in vec) ** 0.5
            if norm > 0:
                vec = [v / norm for v in vec]
            out.append(vec)
        return out

    def __call__(self, input: list[str]) -> list[list[float]]:
        return self._embed(list(input))

    def embed_query(self, input: str | list[str]) -> list[list[float]]:
        texts = [input] if isinstance(input, str) else list(input)
        return self._embed(texts)

    def embed_documents(self, input: list[str]) -> list[list[float]]:
        return self._embed(list(input))

    def name(self) -> str:
        return "offline-hashing"


class OnnxEmbedding:
    """bge-small-zh-v1.5 的 ONNX 推理：CLS pooling + L2 归一化。

    * 池化取 **CLS**（第 0 个 token）—— bge 系列的训练方式就是句子向量 = [CLS]，
      换成 mean pooling 会让「同义不同词」的相似度分布变钝（实测见
      `scripts/_probe_rag_semantic.py` 的对照）。
    * 归一化到单位长度，于是 Chroma 的 L2 距离与余弦相似度一一对应
      （`cos = 1 - d²/2`），阈值可以直接换算。
    * 只用 `tokenizers` + `onnxruntime`，**不导入 torch**。
    """

    def __init__(self, model_dir: Path):
        import json

        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.model_dir = Path(model_dir)
        self._tok = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
        self._tok.enable_truncation(max_length=512)
        self._tok.enable_padding(pad_id=0, pad_token="[PAD]")

        onnx_path = self.model_dir / "onnx" / "model.onnx"
        # CPUExecutionProvider：本机无 GPU；线程数交给 ORT 默认（语料只有几十块）
        self._sess = ort.InferenceSession(
            str(onnx_path), providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._sess.get_inputs()}
        cfg = json.loads((self.model_dir / "config.json").read_text(encoding="utf-8"))
        self.dim = int(cfg.get("hidden_size") or 512)

    @staticmethod
    def looks_ready(model_dir: Path) -> bool:
        """目录里是否具备**跑得起来**的全部文件（不看目录是否存在）。"""
        d = Path(model_dir)
        if not d.exists():
            return False
        for rel in ONNX_REQUIRED:
            f = d / rel
            if not f.exists():
                return False
        # 权重门槛：fp32 导出约 95MB；低于 20MB 基本是半截文件或错误仓库
        try:
            return (d / "onnx" / "model.onnx").stat().st_size > 20 * 1024 * 1024
        except OSError:
            return False

    def name(self) -> str:
        return "bge-small-zh-v1.5-onnx"

    def _encode(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        if not texts:
            return []
        encs = self._tok.encode_batch(list(texts))
        feeds = {}
        if "input_ids" in self._inputs:
            feeds["input_ids"] = np.array([e.ids for e in encs], dtype=np.int64)
        if "attention_mask" in self._inputs:
            feeds["attention_mask"] = np.array(
                [e.attention_mask for e in encs], dtype=np.int64
            )
        if "token_type_ids" in self._inputs:
            feeds["token_type_ids"] = np.zeros(
                (len(encs), len(encs[0].ids)), dtype=np.int64
            )
        hidden = self._sess.run(None, feeds)[0]          # (batch, seq, hidden)
        cls = hidden[:, 0, :].astype(np.float32)          # CLS pooling
        norms = np.linalg.norm(cls, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (cls / norms).tolist()

    def __call__(self, input: list[str]) -> list[list[float]]:
        return self._encode(list(input))

    def embed_query(self, input: str | list[str]) -> list[list[float]]:
        return self._encode([input] if isinstance(input, str) else list(input))

    def embed_documents(self, input: list[str]) -> list[list[float]]:
        return self._encode(list(input))


class EmbeddingFunction:
    """Chroma 兼容的嵌入函数：ONNX 语义模型优先，失败才退到离线哈希。

    ⚠️ 降级**必须留痕**：`get_stats()["semantic"]` 与启动日志都要能看出
       当前是「真语义」还是「词面重叠」。项目纪律里有一条叫「禁止静默降级」，
       这条链路以前只在启动日志里出现过一次，接口层完全看不出来 —— 现在可查。
    """

    def __init__(self, model_dir: Path | None = None):
        self._impl = None
        candidates = [model_dir] if model_dir else [ONNX_MODEL_DIR, MODELSCOPE_MODEL_PATH]
        for cand in candidates:
            if cand and OnnxEmbedding.looks_ready(cand):
                try:
                    self._impl = OnnxEmbedding(cand)
                    logger.info(
                        f"📦 嵌入后端: {self._impl.name()}（{self._impl.dim} 维，ONNX/CPU）"
                        f" ← {cand}"
                    )
                    break
                except Exception as exc:  # noqa: BLE001 - 模型坏了也不能让检索崩
                    logger.warning(f"ONNX 模型加载失败（{cand}）：{type(exc).__name__}: {exc}")

        if self._impl is None:
            self._impl = OfflineHashingEmbedding()
            logger.warning(
                "📦 嵌入后端: 离线哈希（**词面重叠，不是语义**）—— "
                "跑 scripts/fetch_embed_model.py 可装 bge-small-zh（95MB）"
            )

    # ── 对外契约（Chroma embedding function + 本项目自用）──
    @property
    def dim(self) -> int:
        return int(getattr(self._impl, "dim", 0) or 0)

    @property
    def semantic(self) -> bool:
        return not isinstance(self._impl, OfflineHashingEmbedding)

    def name(self) -> str:
        return self._impl.name()

    def __call__(self, input: list[str]) -> list[list[float]]:
        return self._impl(list(input))

    def embed_query(self, input: str | list[str]) -> list[list[float]]:
        return self._impl.embed_query(input)

    def embed_documents(self, input: list[str]) -> list[list[float]]:
        return self._impl.embed_documents(input)


#: 兼容旧名字（历史代码/脚本里 import 过它）
SentenceTransformerEmbedding = EmbeddingFunction


class VectorStore:
    """ChromaDB 向量存储管理"""

    COLLECTION_NAME = "teaching_corpus"

    def __init__(self, persist_dir: Optional[Path] = None):
        self.persist_dir = persist_dir or settings.chroma_dir
        self.persist_dir.mkdir(parents=True, exist_ok=True)

        self._ef = EmbeddingFunction()

        self._client = chromadb.PersistentClient(
            path=str(self.persist_dir),
            settings=ChromaSettings(anonymized_telemetry=False),
        )
        self._collection = None

    # ── 元数据里记着「这批向量是哪个模型算的」──
    def _meta(self) -> dict:
        return {
            "description": "数据结构与算法教学语料库",
            "embedding_model": self._ef.name(),
            "dimension": self._ef.dim,
            "semantic": bool(self._ef.semantic),
        }

    def _stored_meta(self) -> dict:
        """现有 collection 的元数据；拿不到就返回空（视为不匹配）。"""
        try:
            col = self._client.get_collection(
                self.COLLECTION_NAME, embedding_function=self._ef
            )
        except Exception:
            return {}
        return dict(getattr(col, "metadata", None) or {})

    def _matches(self, meta: dict) -> bool:
        """向量是否**同源**：模型名 + 维度都必须一致，缺一不可。

        只比模型名不够 —— 同名模型换导出精度（fp32/int8）维度相同但分布不同；
        只比维度更不够 —— 两个 512 维模型之间向量毫无可比性。
        """
        return (
            meta.get("embedding_model") == self._ef.name()
            and int(meta.get("dimension") or 0) == int(self._ef.dim)
        )

    @property
    def collection(self):
        """获取或创建 collection；**模型变了就重建**（旧向量一条都不能混用）。"""
        if self._collection is None:
            meta = self._stored_meta()
            if meta and not self._matches(meta):
                logger.warning(
                    f"🧹 向量库模型不一致（库内 {meta.get('embedding_model')}/"
                    f"{meta.get('dimension')} 维 ≠ 当前 {self._ef.name()}/{self._ef.dim} 维）"
                    " —— 删除并重建，旧向量不可复用"
                )
                self._client.delete_collection(self.COLLECTION_NAME)
                meta = {}
            if not meta:
                self._collection = self._client.create_collection(
                    self.COLLECTION_NAME,
                    metadata=self._meta(),
                    embedding_function=self._ef,
                )
            else:
                self._collection = self._client.get_collection(
                    self.COLLECTION_NAME, embedding_function=self._ef
                )
        return self._collection

    def ensure_index(self) -> dict:
        """保证索引与当前嵌入后端一致，必要时重建。返回可核对的报告。

        `scripts/build_rag_corpus.py` 与本方法共用同一个重建源
        （`src.rag.corpus.build_cards()`），所以「换模型 → 自动重灌」不需要人跑脚本。
        """
        trail: list[str] = [f"后端 {self._ef.name()}（{self._ef.dim} 维，语义={self._ef.semantic}）"]
        stored = self._stored_meta()
        action = "reused"

        if stored and not self._matches(stored):
            trail.append(
                f"库内 {stored.get('embedding_model')}/{stored.get('dimension')} 维 → 与当前不一致，重建"
            )
            self._client.delete_collection(self.COLLECTION_NAME)
            self._collection = None
            action = "rebuilt"

        col = self.collection
        count = 0
        try:
            count = col.count()
        except Exception:  # noqa: BLE001
            count = 0

        if count == 0:
            from src.rag.corpus import build_cards

            docs = build_cards()
            if docs:
                col.add(
                    ids=[f"{d['metadata']['source']}_{d['metadata'].get('chunk_index', 0)}" for d in docs],
                    documents=[d["content"] for d in docs],
                    metadatas=[d["metadata"] for d in docs],
                )
                count = col.count()
                trail.append(f"灌入 {len(docs)} 张知识点卡片")
                if action == "reused":
                    action = "filled"
            else:
                trail.append("图谱里没有卡片（build_cards 返回空），索引仍为空")

        return {
            "backend": self._ef.name(),
            "dimension": self._ef.dim,
            "semantic": bool(self._ef.semantic),
            "action": action,
            "documents": count,
            "trail": trail,
        }

    def add_documents(self, documents: list[dict]) -> int:
        """批量添加文档到向量库"""
        if not documents:
            return 0

        ids, contents, metadatas = [], [], []
        for i, doc in enumerate(documents):
            source = doc["metadata"].get("source", "unknown")
            chunk_idx = doc["metadata"].get("chunk_index", i)
            ids.append(f"{source}_{chunk_idx}")
            contents.append(doc["content"])
            metadatas.append(doc["metadata"])

        self.collection.add(ids=ids, documents=contents, metadatas=metadatas)
        logger.info(f"💾 向量库: 添加 {len(ids)} 个文档")
        return len(ids)

    def query(
        self,
        query_text: str,
        n_results: int = 5,
        where: Optional[dict] = None,
    ) -> list[dict]:
        """向量相似度查询"""
        results = self.collection.query(
            query_texts=[query_text], n_results=n_results, where=where,
        )
        formatted = []
        if results["documents"] and results["documents"][0]:
            for i, doc in enumerate(results["documents"][0]):
                formatted.append({
                    "content": doc,
                    "metadata": results["metadatas"][0][i] if results["metadatas"] else {},
                    "distance": results["distances"][0][i] if results["distances"] else 0.0,
                })
        return formatted

    def get_stats(self) -> dict:
        """库容量 + **当前嵌入后端**。降级必须可核对，不能只躺在启动日志里。"""
        try:
            count = self.collection.count()
        except Exception:
            count = 0
        return {
            "total_documents": count,
            "collection": self.COLLECTION_NAME,
            "embedding": self._ef.name(),
            "dimension": self._ef.dim,
            "semantic": bool(self._ef.semantic),
        }

    def clear(self):
        try:
            self._client.delete_collection(self.COLLECTION_NAME)
            self._collection = None
            logger.info("🗑️ 向量库已清空")
        except Exception as e:
            logger.error(f"清空失败: {e}")


vector_store = VectorStore()
