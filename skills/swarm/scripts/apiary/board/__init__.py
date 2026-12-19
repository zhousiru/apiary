"""agy's board rules (native_swarm/board), ported: mentions, channels and
visibility, validation. Pure functions over members.json member dicts and
board.jsonl messages; no I/O."""

from .channels import (ALL, MAIN, View, active_channels_text, brief_channel, called_on_in, calls,  # noqa: F401
                       channel_active, channel_mentions, channel_of, channels_at, check_channel_mentions,
                       control_of, current_channels, effective_channels, effective_of,
                       home_channel_in, inherit_channels, is_control, member_sets, member_visible,
                       mentions_in, normalize_channels, prepare_channel_op, registry, role_of, sees,
                       sees_in, unread_count, valid_channel_name, validate_active_channel,
                       validate_channel_name, validate_post_channel, apply_control)
from .format import fmt_msg, fmt_time  # noqa: F401
from .members import (COORDINATOR, added_by, is_killed, is_live, mark_killed,  # noqa: F401
                      new_member_row, ordered, phase)
from .mentions import (Mention, check_member_mentions, check_placeholder_mentions,  # noqa: F401
                       copy_prefix, is_name_rune, mentions, parse_fence_line, scan_member_mentions)
from .validate import (MAX_BRIEF_BYTES, MAX_POST_BYTES, check_live_worker_cap,  # noqa: F401
                       validate_add_members, validate_author, validate_coordinator, validate_kill,
                       validate_live_member, validate_name, validate_post, validate_worker_name)
