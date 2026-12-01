from q0_dataset_panel import reference_chain, reference_roles


def hit(target, start, end):
    return (target, "+", start, end, start, end, 60)


def test_small_primary_and_explicit_roles(tmp_path):
    refs = {k: 1000 for k in ("chr4", "chrUn_KI", "chr1_alt", "salt", "randomID")}
    roles = reference_roles(tmp_path, refs)
    assert roles == dict(chr4="unspecified", chrUn_KI="unplaced-scaffold", chr1_alt="alt-scaffold",
                         salt="unspecified", randomID="unspecified")
    (tmp_path / "assembly_report.txt").write_text("Contig1\tunplaced-scaffold\tna\tna\trandomID\t<>\tna\tPrimary Assembly\t1000\tna\n")
    assert reference_roles(tmp_path, refs)["randomID"] == "unplaced-scaffold"


def test_coverage_not_count_or_pooled_noise():
    roles = dict(A="unspecified", B="unspecified", C="unspecified", U="unplaced-scaffold")
    main = hit("A", 0, 1000)
    assert reference_chain([main, hit("U", 0, 1000)] + [hit("B", 0, 40), hit("C", 40, 80)] * 6, 1000, roles) == [main]
    assert not reference_chain([main, hit("B", 0, 200)], 1000, roles)
    assert not reference_chain([hit("U", 0, 1000), hit("A", 0, 50)], 1000, roles)
