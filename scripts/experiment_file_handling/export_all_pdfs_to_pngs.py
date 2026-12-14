from tcm_utils.io_utils import export_all_pdfs_to_pngs_in_directory, pick_folder

if __name__ == "__main__":
    # Pick a directory
    experiment_dir = pick_folder(key="export_all_pdfs_to_pngs_experiment_dir",
                                 title="Select experiment folder")
    if experiment_dir is None:
        raise SystemExit("No experiment folder selected.")
    export_all_pdfs_to_pngs_in_directory(experiment_dir)
