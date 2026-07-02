import time
import re
from typing import Dict, Any, List, Optional
import weaviate
from sentence_transformers import SentenceTransformer, CrossEncoder
from groq import Groq
from config import settings 

class RAGEngineService:
    def __init__(self):
        """
        Initializes Stage 4 Multi-Strategy Retrieval Pipeline with independent 
        Keyword, Semantic, and Hybrid execution modules.
        """
        print(f"[{time.strftime('%X')}] Booting Stage 4 Search & Retrieval Service Stack...")
        
        # 1. Local Vectorizer & Reranker Setups
        self.embed_model = SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')
        self.reranker_model = CrossEncoder('cross-encoder/ms-marco-MiniLM-L-6-v2')
        
# 2. Weaviate Cloud Sockets Setup with Aggressive Timeout Cushions
        cluster_url = settings.WEAVIATE_URL
        api_key = settings.WEAVIATE_API_KEY
        
        if not cluster_url or not api_key:
            raise ValueError("Missing WEAVIATE_URL or WEAVIATE_API_KEY in system settings mappings.")
            
        clean_url = cluster_url.replace("https://", "").replace("http://", "").strip().rstrip('/')
        
        # FIXED: Added init timeout cushions and skip_init_checks=True to bypass gRPC handshake drops
        self.weaviate_client = weaviate.connect_to_weaviate_cloud(
            cluster_url=clean_url,
            auth_credentials=weaviate.auth.AuthApiKey(api_key=api_key),
            skip_init_checks=True,  # Bypasses the strict upfront gRPC ping blocking
            additional_config=weaviate.config.AdditionalConfig(
                timeout=weaviate.config.Timeout(connection=60, read=90, init=30)  # Extended metrics cushion
            )
        )
        self.collection_name = "Judgments"
        
        # 3. Groq Client Engine Initializations
        groq_key = settings.LLM_API_KEY
        if not groq_key:
            raise ValueError("Missing LLM_API_KEY configuration variable inside settings.")
        self.groq_client = Groq(api_key=groq_key)
        self.model_name = settings.LLM_MODEL if settings.LLM_MODEL else "llama-3.3-70b-versatile"

    def _sanitize_legal_query(self, query: str) -> str:
        """
        Handles Pakistani legal-citation conventions in the query string layer.
        Normalizes variations like '2026PHC153' or '2026 PHC153' into '2026 PHC 153'.
        """
        # Match pattern: Year followed by citation journal followed by numbers
        match = re.search(r'(\d{4})\s*(PHC|SHC)\s*(\d+)', query, re.IGNORECASE)
        if match:
            year, journal, page = match.groups()
            return f"{year} {journal.upper()} {page}"
        return query

    def keyword_search(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """
        STRATEGY 1: Pure Sparse Keyword Search (BM25 Equivalent) over the index.
        """
        sanitized_query = self._sanitize_legal_query(query)
        collection = self.weaviate_client.collections.get(self.collection_name)
        
        response = collection.query.bm25(
            query=sanitized_query,
            limit=top_k,
            return_properties=["case_id", "case_title", "google_drive_url", "text_content", "chunk_index"]
        )
        return [obj.properties for obj in response.objects]

    def semantic_search(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        """
        STRATEGY 2: Pure Dense Semantic Search using local vector generation.
        """
        query_vector = self.embed_model.encode(query).tolist()
        collection = self.weaviate_client.collections.get(self.collection_name)
        
        response = collection.query.near_vector(
            near_vector=query_vector,
            limit=top_k,
            return_properties=["case_id", "case_title", "google_drive_url", "text_content", "chunk_index"]
        )
        return [obj.properties for obj in response.objects]

    def hybrid_search(self, query: str, top_k: int = 5, alpha: float = 0.5) -> List[Dict[str, Any]]:
        """
        STRATEGY 3: Hybrid Search with configurable alpha fusion weight matrix.
        alpha=0.0 means Pure Keyword (BM25), alpha=1.0 means Pure Vector Semantic.
        """
        sanitized_query = self._sanitize_legal_query(query)
        query_vector = self.embed_model.encode(query).tolist()
        collection = self.weaviate_client.collections.get(self.collection_name)
        
        response = collection.query.hybrid(
            query=sanitized_query,
            vector=query_vector,
            alpha=alpha,
            limit=top_k * 2,  # Fetch larger pool for cross-encoder filtering space
            return_properties=["case_id", "case_title", "google_drive_url", "text_content", "chunk_index"]
        )
        
        candidates = [obj.properties for obj in response.objects]
        if not candidates:
            return []

        # Execute local Cross-Encoder reranking over fused candidate arrays
        rerank_pairs = [[query, doc.get("text_content", "")] for doc in candidates]
        scores = self.reranker_model.predict(rerank_pairs)
        
        for idx, score in enumerate(scores):
            candidates[idx]["_rerank_score"] = float(score)
            
        candidates.sort(key=lambda x: x["_rerank_score"], reverse=True)
        return candidates[:top_k]

    def execute_pipeline_retrieval(self, query: str, strategy: str = "hybrid", top_k: int = 5, alpha: float = 0.5) -> List[Dict[str, Any]]:
        """
        Unified routing entry-point making all strategies independently invokable for head-to-head metrics.
        """
        if strategy == "keyword":
            return self.keyword_search(query, top_k=top_k)
        elif strategy == "semantic":
            return self.semantic_search(query, top_k=top_k)
        else:
            return self.hybrid_search(query, top_k=top_k, alpha=alpha)

    def generate_grounded_answer(self, question: str, strategy: str = "hybrid", top_k: int = 3) -> Dict[str, Any]:
        """
        Orchestrates cross-strategy context lookups and passes cited configurations straight into Groq completion layers.
        """
        contexts = self.execute_pipeline_retrieval(question, strategy=strategy, top_k=top_k)
        
        if not contexts:
            return {
                "answer": "Based on the current indexed records, I am unable to locate specific precedent facts for this inquiry.",
                "citations": []
            }
            
        context_str = ""
        citations_tracker = []
        
        for idx, ctx in enumerate(contexts):
            context_str += f"\n--- [DOCUMENT REFERENCE KEY #{idx+1}] ---\n"
            context_str += f"Case ID: {ctx.get('case_id')}\n"
            context_str += f"Title: {ctx.get('case_title')}\n"
            context_str += f"Content: {ctx.get('text_content')}\n"
            
            citations_tracker.append({
                "source_index": idx + 1,
                "case_id": ctx.get("case_id"),
                "case_title": ctx.get("case_title"),
                "document_backup_link": ctx.get("google_drive_url")
            })

        system_instructions = (
            "You are an expert Judicial Research AI Assistant serving the Peshawar High Court. "
            "Your task is to analyze the user's legal inquiry based ONLY on the provided document references.\n\n"
            "STRICT GROUNDING DIRECTIVES:\n"
            "1. Answer the query thoroughly using legal facts found directly in the text snippets.\n"
            "2. Cite your sources directly inside the text paragraphs using matching bracket reference indices (e.g., [DOCUMENT REFERENCE KEY #1]).\n"
            "3. If the provided references do not contain the answer, state clearly: 'Based on the current indexed records, I am unable to locate specific precedent facts for this inquiry.' Do NOT synthesize answers or hallucinate legal provisions outside the provided context."
        )
        
        user_prompt = f"PROVIDED CONTEXT DOCUMENTS:\n{context_str}\n\nUSER QUESTION: {question}\n\nGROUNDED LEGAL RESPONSE:"

        completion = self.groq_client.chat.completions.create(
            messages=[
                {"role": "system", "content": system_instructions},
                {"role": "user", "content": user_prompt}
            ],
            model=self.model_name,
            temperature=0.1,
            max_tokens=1024
        )
        
        return {
            "answer": completion.choices[0].message.content,
            "citations": citations_tracker
        }

    def close(self):
        """Clean connection pool closures."""
        if hasattr(self, "weaviate_client") and self.weaviate_client:
            print(f"[{time.strftime('%X')}] Closing RAG service connection to Weaviate Cloud...")
            self.weaviate_client.close()