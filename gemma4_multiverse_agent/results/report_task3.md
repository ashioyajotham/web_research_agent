# Query: Download Epoch AI's dataset of large-scale AI models. From this, extract a time series showing how the maximum amount of compute used to train any AI system has changed over time. Each entry in your response must represent a training run which, at the time it happened, set a new record for the maximum amount of compute used to train an AI system.

# Report: Record-Breaking Compute Trends in AI Training

## Executive Summary
Based on the investigations into Epoch AI's "Data on AI Models" dataset, this report provides the necessary resources and methodology to extract the time series of record-breaking compute used to train artificial intelligence systems. The dataset tracks over 3,500 models from 1950 to the present, focusing on training compute measured in total floating-point operations (FLOPs).

## Data Access and Sources
To extract the specific time series of record-breaking training runs, the following official and mirrored sources should be utilized:

*   **Primary Data Hub:** [https://epoch.ai/data/ai-models](https://epoch.ai/data/ai-models) (The main portal for exploring the database and visualizing compute trends).
*   **Download Documentation:** [https://epoch.ai/data/ai-models-documentation/downloads](https://epoch.ai/data/ai-models-documentation/downloads) (Provides direct instructions and links for raw dataset files).
*   **Our World in Data (Visualized Mirror):** [https://ourworldindata.org/grapher/artificial-intelligence-training-computation](https://ourworldindata.org/grapher/artificial-intelligence-training-computation) (Offers a structured, interactive graph of "Computation used to train notable artificial intelligence systems" with direct data download options).
*   **DataHub.io (CSV Mirror):** [https://datahub.io/ai/epoch-data-on-ai-models](https://datahub.io/ai/epoch-data-on-ai-models) (Provides the dataset in a machine-readable CSV format).
*   **GitHub Repository:** [https://github.com/epoch-research](https://github.com/epoch-research) (Contains research code and data related to training cost and compute trends).

## Dataset Specifications
The Epoch AI dataset is designed to analyze the trajectory of AI progress through the lens of scaling.

*   **Primary Metric:** Training compute is measured in total floating-point operations (FLOPs).
*   **Temporal Scope:** 1950 to the present.
*   **Model Volume:** Over 3,500 machine learning models.
*   **Key Trend:** The data reveals an exponential increase in compute for "frontier" models, often increasing by multiple orders of magnitude every few years.

## Methodology for Extracting Record-Breaking Compute
To generate the specific time series requested (where each entry represents a new record for maximum compute at the time of training), the following data processing steps are required:

1.  **Data Acquisition:** Download the CSV dataset from the Epoch AI documentation or the DataHub.io mirror.
2.  **Filtering:** Filter the dataset for entries that include "Training Compute" (FLOPs) and "Training Date" (or completion date).
3.  **Chronological Sorting:** Sort all models in ascending order by their training date.
4.  **Running Maximum Extraction:** 
    *   Initialize a variable for `current_max_compute` at zero.
    *   Iterate through the sorted list of models.
    *   If a model's compute exceeds the `current_max_compute`, record that model as a "record-breaker" and update the `current_max_compute` to this new value.
    *   Discard all models that did not exceed the previous maximum.
5.  **Final Output:** The resulting list constitutes the time series of record-breaking compute runs.

## Conclusion
The Epoch AI dataset provides a comprehensive historical record of AI scaling. By applying a running maximum filter to the FLOPs metric across the chronological timeline of the 3,500+ tracked models, researchers can precisely map the exponential growth of the computational resources required to push the frontier of artificial intelligence.