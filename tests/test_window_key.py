"""The window key: one per user, in the private runtime folder, so every bridge serves the page
under the same path and a window left open finds the next one. Other users on the machine can
reach the port; they must not be able to read the key."""

import os
import stat

from prism_voice.handover import WINDOW_KEY_NAME, VoiceHandover


def handover(folder) -> VoiceHandover:
    return VoiceHandover(folder, 0, lambda *args, **kwargs: None)


def mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_the_first_bridge_makes_a_key_only_this_user_can_read(own_handover_folder):
    key = handover(own_handover_folder).window_key()
    saved = own_handover_folder / WINDOW_KEY_NAME
    assert not key.page_may_wait  # No earlier bridge: no window to wait for.
    assert len(key.value) >= 22 and saved.read_text() == key.value
    assert mode(saved) == 0o600 and mode(own_handover_folder) == 0o700
    assert os.lstat(saved).st_uid == os.getuid()


def test_the_next_bridge_serves_the_same_key_and_may_wait_for_its_window(own_handover_folder):
    first = handover(own_handover_folder).window_key()
    handover(own_handover_folder).let_go_of_window_key(page_attached=True)
    second = handover(own_handover_folder).window_key()
    assert second.value == first.value and second.page_may_wait


def test_letting_go_with_no_page_attached_makes_the_next_key_new(own_handover_folder):
    first = handover(own_handover_folder).window_key()
    handover(own_handover_folder).let_go_of_window_key(page_attached=False)
    assert not (own_handover_folder / WINDOW_KEY_NAME).exists()
    second = handover(own_handover_folder).window_key()
    assert second.value != first.value and not second.page_may_wait


def test_a_key_file_others_could_read_is_not_used_and_is_replaced(own_handover_folder):
    saved = own_handover_folder / WINDOW_KEY_NAME
    seen_by_others = "k" * 22
    saved.write_text(seen_by_others)
    saved.chmod(0o644)
    key = handover(own_handover_folder).window_key()
    assert key.value != seen_by_others and not key.page_may_wait
    assert mode(saved) == 0o600 and saved.read_text() == key.value


def test_a_link_in_place_of_the_key_file_is_not_followed(own_handover_folder, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    planted = "p" * 22
    elsewhere.write_text(planted)
    elsewhere.chmod(0o600)
    (own_handover_folder / WINDOW_KEY_NAME).symlink_to(elsewhere)
    key = handover(own_handover_folder).window_key()
    assert key.value != planted
    assert elsewhere.read_text() == planted  # Neither read nor written through the link.
    assert not (own_handover_folder / WINDOW_KEY_NAME).is_symlink()


def test_in_a_folder_others_can_enter_no_key_is_kept(own_handover_folder):
    own_handover_folder.chmod(0o755)
    key = handover(own_handover_folder).window_key()
    assert not key.page_may_wait
    assert not (own_handover_folder / WINDOW_KEY_NAME).exists()
