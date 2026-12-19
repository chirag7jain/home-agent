#!/bin/bash
cd "$(dirname "$0")" && exec .venv/bin/python -m home_agent "$@"
