// Private entry point for a Win64 Development Insights build; see memory_query.py.
#include "../Intermediate/Build/Win64/x64/UnrealInsights/Development/UnrealInsights/PerModuleInline.gen.cpp"
#include "Programs/UnrealInsights/Private/UnrealInsightsMain.cpp"
#include "Programs/UnrealInsights/Private/Windows/WindowsUnrealInsightsMain.cpp"
#include "Common/ProviderLock.h"
#include "Misc/FileHelper.h"
#include "TraceServices/ITraceServicesModule.h"
#include "TraceServices/AnalysisService.h"
#include "TraceServices/Model/AllocationsProvider.h"
#include "TraceServices/Model/Bookmarks.h"
#include "TraceServices/Model/Callstack.h"
#include "TraceServices/Model/Definitions.h"
#include "TraceServices/Model/MetadataProvider.h"
#include "TraceServices/Model/Strings.h"
#include <cstdio>

using namespace TraceServices;
using Allocations = IAllocationsProvider;

static const TCHAR* Display(const TCHAR* value) { return value ? value : TEXT(""); }

static void ReadAsset(const Allocations::FAllocation& alloc, const IMetadataProvider& meta,
                      const IDefinitionProvider& defs, uint16 type, const FMetadataSchema& schema,
                      const TCHAR* (&labels)[3])
{
    FProviderReadScopeLock metaLock(meta), definitionsLock(defs);
    meta.EnumerateMetadata(alloc.GetAllocThreadId(), alloc.GetMetadataId(),
        [&](uint32, uint16 currentType, const void* data, uint32) {
            if (currentType != type) return true;
            auto reader = schema.Reader();
            for (uint8 field = 0; field < 3; ++field) {
                auto ref = reader.GetValueAs<UE::Trace::FEventRef32>((uint8*)data, field);
                if (auto name = defs.Get<FStringDefinition>(*ref)) labels[field] = name->Display;
            }
            return false;
        });
}

static bool ExportInterval(const IAnalysisSession& session, const Allocations& provider,
                           double start, double end, FILE* file, TSet<uint32>& stackIds)
{
    const auto* meta = ReadMetadataProvider(session);
    const auto* defs = ReadDefinitionProvider(session);
    uint16 type = 0;
    const FMetadataSchema* schema = nullptr;
    if (meta && defs) {
        FProviderReadScopeLock lock(*meta);
        type = meta->GetRegisteredMetadataType(TEXT("Asset"));
        if (type != uint16(-1)) schema = meta->GetRegisteredMetadataSchema(type);
    }
    TMap<uint32, FString> heaps;
    {
        FProviderReadScopeLock lock(provider);
        provider.EnumerateRootHeaps([&](HeapId id, const auto& spec) { heaps.Add(id, spec.Name); });
    }
    const auto query = provider.StartQuery({Allocations::EQueryRule::aAfaBf, start, end, 0, 0});
    if (!query) return false;
    for (;;) {
        auto state = provider.PollQuery(query);
        if (state.Status == Allocations::EQueryStatus::Done) return !ferror(file);
        if (state.Status == Allocations::EQueryStatus::Unknown) return false;
        if (state.Status == Allocations::EQueryStatus::Working) {
            FPlatformProcess::Sleep(0.005f);
            continue;
        }
        FProviderReadScopeLock lock(provider);
        while (auto page = state.NextResult()) {
            for (uint32 i = 0; i < page->Num(); ++i) {
                auto a = page->Get(i);
                if (a->IsHeap() || a->IsSwap()) continue;
                const TCHAR* labels[3] = {};
                if (schema && a->GetMetadataId() != IMetadataProvider::InvalidMetadataId)
                    ReadAsset(*a, *meta, *defs, type, *schema, labels);
                const bool decline = a->GetStartTime() <= start && a->GetEndTime() <= end;
                const FString* heap = heaps.Find(a->GetRootHeap());
                stackIds.Add(a->GetAllocCallstackId());
                fwprintf(file, L"%d\t%llu\t%u\t%ls\t%ls\t%ls\t%ls\t%ls\t%u\n",
                         decline ? -1 : 1, a->GetSize(), unsigned(a->GetRootHeap()),
                         heap ? **heap : L"", Display(provider.GetTagFullPath(a->GetTag())),
                         Display(labels[2]), Display(labels[0]), Display(labels[1]), a->GetAllocCallstackId());
            }
        }
    }
}

void FUserInterfaceCommand::Run(bool, const FString& trace)
{
    FString dir;
    FParse::Value(FCommandLine::Get(), TEXT("-tables="), dir);
    TArray<FString> names;
    if (!FFileHelper::LoadFileToStringArray(names, *(dir / TEXT("markers.txt"))) || names.Num() < 2) return;
    auto service = FModuleManager::LoadModuleChecked<ITraceServicesModule>("TraceServices").GetAnalysisService();
    auto session = service->Analyze(*trace);
    if (!session) return;
    FAnalysisSessionReadScope lock(*session);
    auto provider = ReadAllocationsProvider(*session);
    if (!provider) return;
    {
        FProviderReadScopeLock allocationLock(*provider);
        if (!provider->HasAllocationEvents()) return;
    }
    auto open = [&](const FString& name) { return _wfopen(*(dir / name), L"w, ccs=UTF-8"); };
    FILE* bookmarks = open(TEXT("bookmarks.tsv"));
    if (!bookmarks) return;
    TMap<FString, TArray<double>> times;
    ReadBookmarkProvider(*session).EnumerateBookmarks(0, DBL_MAX, [&](const FBookmark& b) {
        fwprintf(bookmarks, L"%.9f\t%ls\n", b.Time, b.Text);
        if (names.Contains(b.Text)) times.FindOrAdd(b.Text).Add(b.Time);
    });
    if (fclose(bookmarks)) return;
    TSet<uint32> ids;
    for (int i = 1; i < names.Num(); ++i) {
        auto a = times.Find(names[i-1]);
        auto b = times.Find(names[i]);
        if (!a || !b || a->Num() != 1 || b->Num() != 1 || (*a)[0] >= (*b)[0]) return;
        FILE* rows = open(FString::Printf(TEXT("interval-%d.tsv"), i));
        if (!rows) return;
        bool ok = ExportInterval(*session, *provider, (*a)[0], (*b)[0], rows, ids);
        if (fclose(rows) || !ok) return;
    }
    FILE* sf = open(TEXT("stacks.tsv"));
    if (!sf) return;
    if (auto stacks = ReadCallstacksProvider(*session)) {
        for (uint32 id : ids) {
            auto cs = stacks->GetCallstack(id);
            fwprintf(sf, L"%u", id);
            if (cs) for (uint8 j = 0; j < cs->Num(); ++j) {
                auto fr = cs->Frame(j);
                fwprintf(sf, L"\t%llx:%ls", fr->Addr, fr->Symbol ? Display(fr->Symbol->Name) : L"");
            }
            fputwc(L'\n', sf);
        }
    }
    if (fclose(sf)) return;
    FFileHelper::SaveStringToFile(TEXT("complete"), *(dir / TEXT("query.done")));
}
