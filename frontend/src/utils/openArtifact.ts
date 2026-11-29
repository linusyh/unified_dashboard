export const OPEN_ARTIFACT_EVENT = 'aod:open-artifact'

export function openArtifactInTab(artifactId: string): void {
  window.dispatchEvent(new CustomEvent<string>(OPEN_ARTIFACT_EVENT, { detail: artifactId }))
}
