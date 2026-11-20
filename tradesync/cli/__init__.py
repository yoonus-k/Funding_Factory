"""Batch command line.

Deliberately empty of re-exports: `main` is both the module name and the entry
function, and binding the function here would shadow the module for anything
doing `from tradesync.cli import main`.
"""
