# Deploy the Moving Out annotation app

The image serves conversation annotation and dependency parsing in `prepared_only` mode. Import an offline-prepared session or reopen one saved on the server. The browser loads React from the same CDN as the existing UI.

## Local smoke test

Run from the repository root in PowerShell with Docker running Linux containers. The named volumes keep test saves out of the repository and persist after you remove the container.

```powershell
docker build --platform linux/amd64 -t movingout-annotation:local .
docker run --rm --name movingout-annotation -p 127.0.0.1:8000:8000 `
  --mount type=volume,source=movingout-annotation-local-sessions,target=/app/saved_datasets `
  --mount type=volume,source=movingout-annotation-local-metrics,target=/app/eval_data `
  movingout-annotation:local
```

Open [the local annotation app](http://127.0.0.1:8000/?server=1). Under **Dependency parsing**, open a bundled session from **Saved sessions** or use **Import and open** with a new prepared session folder. A session contains `<stem>_speech.json`, `<stem>_labeled.json`, `<stem>_full_replay.mp4` and `<stem>_partial_replay.mp4`. Raw WAV files and trajectory JSON are unnecessary for import.

The bundled session `choose_target_area_two_full_difficulty_1_seed_12_20260726145256` has both replays and four dependency relations. Edit an action or relation, click **Save graph**, then stop the container and run the same `docker run` again. Select the session and **Partial** replay, open it, and confirm the edit. The same session is available in **Conversation annotation**. A second import with the same stem returns HTTP 409. Use **Open saved session** to resume it.

## Azure setup

Use a subscription and resource group approved for this app. You need a recent Azure CLI with Bicep and permissions to create resources and grant `AcrPull` to the app's managed identity. An Entra application owner or administrator must be able to register the sign-in app and configure its credentials.

```powershell
az login
$annotationAzure = @{
    SubscriptionId = '<subscription-id>'
    ResourceGroup = '<resource-group>'
    Location = '<azure-region>'
    AppName = '<container-app-name>'
}
./infra/azure/deploy-annotation.ps1 @annotationAzure -PrepareOnly
```

`PrepareOnly` creates the resource group if needed, Container Apps environment, registry, managed identity and two Azure Files shares. It prints the Entra redirect URI. Add that URI as a **Web** redirect URI under **App registrations** in Microsoft Entra. Set Supported account types to accounts in your organizational directory, create a client secret, and copy the **Application (client) ID**. Obtain the **Object ID** of each editor from Entra Users. If the tenant requires admin consent or enterprise app assignment, have an application owner or administrator complete those steps.

```powershell
./infra/azure/deploy-annotation.ps1 @annotationAzure `
  -EntraClientId '<application-client-id>' `
  -EditorObjectId '<your-entra-user-object-id>'
```

The script prompts for the secret value, builds in Azure Container Registry, deploys one Consumption replica and enables external HTTPS ingress after Entra authentication is configured. Use `-BuildLocally` if your subscription lacks ACR cloud builds and you have Docker and image push permissions. A redeployment temporarily switches ingress to internal while Azure updates the auth configuration. The Azure Files shares persist when the image or revision changes.

Before importing a real session, verify that anonymous visitors are redirected to sign-in, an account outside the configured editor list cannot open the app, and an editor can open and save a session. Use the app URL printed by the script. The app maintains one shared copy of each session. Coordinate edits if two annotators need to work on the same session.
