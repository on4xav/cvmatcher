#!/bin/bash
cd "$(dirname "$0")"
export LLM_BACKEND=auto
export OLLAMA_MODEL=qwen2.5:3b
export OFFRES_MAJ_HEURES=24
export HOST=0.0.0.0
exec venv/bin/python cv_matcher_public.py
