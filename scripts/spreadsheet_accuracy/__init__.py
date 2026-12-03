"""Measures how well the spreadsheet reader reads OE and Rincian Penawaran
workbooks: a synthetic set with answer keys, the tool that compares each
reading with its key, and the guards on what a real AI run may cost.

Run by Hery on his laptop (`python -m scripts.spreadsheet_accuracy`); never by
the automated tests, which use a fake AI.
"""
