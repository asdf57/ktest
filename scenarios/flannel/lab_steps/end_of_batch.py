"""Lab step between batches: uninstall the CPU hog, boot chaos and lock contention experiments, so the next
batch starts without the last trial's boot load. Not a test: it reboots nothing and checks nothing.
(lab: the hardening*.sh scripts after every run-batch.sh call)"""

from flannel.lab import Lab

from ktest import PlayToggle, Test, scenario


@scenario(requires=["ansible.play"])
def end_of_batch(t: Test) -> None:
    lab = Lab(t)
    boot_load_plays = [
        f"{lab.lab_dir}/cpu_hog/play.yml",
        f"{lab.lab_dir}/boot_chaos/play.yml",
        f"{lab.experiments}/lock_contention/play.yml",
    ]
    for play in boot_load_plays:
        PlayToggle(play).set(t, lab.node, False)
