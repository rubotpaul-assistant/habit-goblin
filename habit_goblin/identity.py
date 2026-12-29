"""How this server introduces itself in the MCP handshake.

Claude reads the icon only as an inline PNG or JPEG of 64 to 128 px under 10 KB,
and drops serverInfo past about 16,000 characters, so the PNG is written out
here instead of linked. The drawing it comes from is public/goblins/habit.svg
in Geoffe-Ga/creekmasons-auth.
"""

from mcp_types import Icon

WEBSITE_URL = "https://geoffe-gallinger.com/workshop/habit-goblin/"
DESCRIPTION = "Keeps track of the habits you've set and which ones are due today."
INSTRUCTIONS = (
    "Habit Goblin keeps habits, their schedules and what was recorded against them "
    "for the signed-in account. Asking what is due needs the person's IANA time zone, "
    "such as America/Los_Angeles. A day with nothing recorded is blank, not a miss. "
    "Changing or deleting a record needs its current version number, which the list "
    "tools return. habit_show_dashboard draws today's habits as a card. For someone "
    "who turned Habit Goblin on in Adepthood, the habits are the ones in their "
    "Adepthood account, and their ids start with adepthood-. Those can be read, "
    "checked off, or logged with an amount in the goal's unit. Everything else about "
    "them is done in the Adepthood app. Their days follow the account's own time zone, "
    "a record holds its day, not the time of it, and habit_events_list goes back a "
    "year. If an answer carries a notice, say it once in a conversation."
)
_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAIAAAACACAMAAAD04JH5AAAAwFBMVEXcgyYbGBWLvk77+PIgHReQxlEnIx"
    "rmiScRDQltnDl7p0U2NylZczXMeiVuRx1QZTBQNhtymUGqaCJmhjtFVSqQWiAuKiU7RiWGhH1xojsuMx5r"
    "aGKsqqPOzMXj4tymo51DRTVWU024tq9gfjm6cSTs6+WdYSGArUnY1tB9sER+UB9BLhpNSkR4dW+CUh+Nio"
    "SYlY9hXliBfnia1FbGxL5gPx1lYlyhnpjzkClCPzjAvrjh39kAAAAAAAAAAAAAAAAPtxQvAAAAQHRSTlP/"
    "//////////////////////////////////////////////////////////////////////////////8AAA"
    "AAMcJ+KgAACThJREFUeNrtW4dW4zoQRcaSHTuxE9JIgCWhLG17e+3//+tpippLSGXPnhMdymI5mqspd6SR"
    "9uTk2I7t2I7t2I7t2P7sluj22wSD6J5u7q83lN47Gxf9vqL20u8X47PeG2HQUs4+9ZWoNdV/Pjs5OAY99+"
    "cXEBfXGoJ47h0UQpLcFTEJr2uAnsbF3eEgJL0CBVkN+LL5qf5R9JIDTX+sWIQVTU5oYeBP/TU+hBKSXh9H"
    "5x9qWg4HWRbplmWDYbmY2y79o79/JSRnimevv6fdQSQrLRp0p9yt31Nne0aQvOex9dzLDAVWGjzLSmVfe7"
    "8JggS/Vr0wtgOXD3XhDkRUxubFcbK+zEKpYhUEnr/+mmbt4glCNjXvrtJBQjL5jwK96i5pt78Zs7taPEHo"
    "mrfb/SC5w9Ap+AVwL9RZ0uL/ikaMh6+KRwgdfl+1xEKCFgVXDcdvC56kz+MN1pKvEQx4xH6yKqAdQrUyeJ"
    "JnfjtbU75GkDGC52RlQCt/huS6zzUzJHfML5215YMOeLyaYyXJJ2HFsYYsAABWM4MxQHcD+RpBt9kIjk99"
    "AIWj2JoZdATgSNON5GsEU/pcdTRSP8vjKNBKsSaA75ASXsD9hXrYFMCDwg++hMFvheDPT4mhGZRhfdEzA/"
    "ZtbADfCI6OQP3G+wgd94Gb6b9y5jDosjSKHhCLebQ5gGiOH7VekIwtS0+zHP/JLspEIDJZVs1gPGC4sXyN"
    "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"
)
ICONS = [
    Icon(src=f"data:image/png;base64,{_PNG}", mime_type="image/png", sizes=["128x128"])
]
