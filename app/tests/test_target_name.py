from services import transfer


def test_default_target_name_from_parent_folder():
    picks = ["B 八仙！(2026)/八仙！.All.Wishes.Come.True.2026.2160p.YK.HQ.WEB-DL.H265.DV.DTS-QuickIO.mkv"]
    assert transfer._default_target_name(picks) == "八仙！(2026)"


def test_default_target_name_single_file():
    assert transfer._default_target_name(["movie.mkv"]) == "movie"


def test_default_target_name_folder_only():
    assert transfer._default_target_name(["Some Show/EP01.mkv"]) == "Some Show"


def test_default_target_name_empty():
    assert transfer._default_target_name([]) == ""
    assert transfer._default_target_name([""]) == ""
