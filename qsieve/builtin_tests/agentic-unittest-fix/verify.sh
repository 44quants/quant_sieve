#!/usr/bin/env bash
# Verifier lives OUTSIDE the workspace ($QSIEVE_TEST_DIR) so the agent
# cannot edit its own grading logic. SCORE=<0..1> on stdout sets the grade.
python3 "$QSIEVE_TEST_DIR/verify.py"
