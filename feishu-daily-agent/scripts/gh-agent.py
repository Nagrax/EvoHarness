"""Use the dedicated GitHub account only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from zale.workflows.github_publish import AgentCLI

if __name__ == "__main__":
    print(AgentCLI().run("gh", *sys.argv[1:]))
