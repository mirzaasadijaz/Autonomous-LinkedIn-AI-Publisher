"""Safety core for the AI Content Publisher.

Everything that decides whether content may reach LinkedIn lives in this
package: workflow states, the persistent store, human approval, fact-check
parsing, the LinkedIn client and the publishing gate. The LangGraph agents
(``agent.py`` / ``nodes.py``) can only *produce drafts*; they have no path to
the publishing gate.
"""
