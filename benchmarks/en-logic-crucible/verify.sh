#!/usr/bin/env bash
# Verifier lives OUTSIDE the workspace ($QSIEVE_TEST_DIR) so the model
# cannot touch its own grading logic. SCORE=<0..1> on stdout sets the grade.
python3 "$QSIEVE_TEST_DIR/verify.py"
