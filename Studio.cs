using Microsoft.Win32;
using System;
using System.Collections;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Data;
using System.Windows.Input;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using System.Xml;

namespace AlamSubStudio
{
    public sealed class Cue
    {
        public int Id { get; set; }
        public string Start { get; set; }
        public string End { get; set; }
        public string Text { get; set; }
        public bool Flag { get; set; }
    }

    internal static class Program
    {
        [STAThread]
        public static void Main()
        {
            try
            {
                var app = new Application();
                var studio = new Studio();
                app.Run(studio.Window);
            }
            catch (Exception error)
            {
                MessageBox.Show(error.Message, "AlamSub Studio", MessageBoxButton.OK, MessageBoxImage.Error);
            }
        }
    }

    public sealed class Studio
    {
        private readonly string root = AppDomain.CurrentDomain.BaseDirectory;
        private readonly string temp = Path.Combine(Path.GetTempPath(), "AlamSubStudio-" + Guid.NewGuid().ToString("N"));
        private readonly JavaScriptSerializer serializer = new JavaScriptSerializer { MaxJsonLength = 8000000 };
        private readonly ObservableCollection<Cue> rows = new ObservableCollection<Cue>();
        private readonly DispatcherTimer seekTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(180) };
        private readonly DispatcherTimer etaTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(350) };
        private readonly Stopwatch clock = new Stopwatch();
        private readonly VideoSurface surface = new VideoSurface();
        private readonly DataGrid review;
        private readonly Slider timeline;
        private readonly ComboBox quality, hardware, region;
        private readonly ICollectionView view;
        private bool busy, closing, dirty, loadingPreview, sliderQuiet, regionQuiet;
        private int previewRevision;
        private double duration, etaAnchor, processedRatio;
        private double? etaRemaining;
        private string video, output, marker, decoder;

        public Window Window { get; private set; }

        public Studio()
        {
            Directory.CreateDirectory(temp);
            string layout = Path.Combine(root, "Studio.xaml");
            if (!File.Exists(layout)) throw new InvalidOperationException("Place Studio.xaml beside AlamSub.exe.");
            using (var source = XmlReader.Create(layout, new XmlReaderSettings { DtdProcessing = DtdProcessing.Prohibit }))
                Window = (Window)XamlReader.Load(source);
            if (SynchronizationContext.Current == null)
                SynchronizationContext.SetSynchronizationContext(new DispatcherSynchronizationContext(Window.Dispatcher));
            review = Find<DataGrid>("Review");
            timeline = Find<Slider>("Timeline");
            quality = Find<ComboBox>("Quality");
            hardware = Find<ComboBox>("Hardware");
            region = Find<ComboBox>("Region");
            Find<Grid>("PreviewHost").Children.Insert(0, surface);
            surface.RegionChanged += delegate
            {
                if (regionQuiet) return;
                regionQuiet = true;
                region.SelectedIndex = 2;
                regionQuiet = false;
            };
            view = CollectionViewSource.GetDefaultView(rows);
            view.Filter = item => {
                var cue = (Cue)item;
                return (Find<CheckBox>("FlaggedOnly").IsChecked != true || cue.Flag) &&
                    (cue.Text ?? "").IndexOf(Find<TextBox>("Search").Text, StringComparison.OrdinalIgnoreCase) >= 0;
            };
            review.ItemsSource = view;
            DrawMeter(0);
            Wire();
            State(false);
        }

        private T Find<T>(string name) where T : FrameworkElement { return (T)Window.FindName(name); }
        private void Label(string name, string value) { Find<TextBlock>(name).Text = value; }
        private void Button(string name, Action action) { Find<Button>(name).Click += delegate { action(); }; }

        private void Wire()
        {
            Button("OpenVideo", PickVideo);
            Button("OpenSrt", PickSrt);
            Button("CancelScan", Cancel);
            Button("ResetRegion", () => SetRegion(0));
            Button("Export", Export);
            Button("ShowFile", () => {
                if (output != null && File.Exists(output)) Process.Start("explorer.exe", "/select,\"" + output + "\"");
            });
            Button("SeekCue", SeekCue);
            Button("AddCue", AddCue);
            Button("RemoveCue", () => {
                if (review.SelectedItem is Cue && rows.Remove((Cue)review.SelectedItem)) { dirty = true; State(false); }
            });
            Button("Minimize", () => Window.WindowState = WindowState.Minimized);
            Button("Maximize", ToggleMaximize);
            Button("CloseApp", Window.Close);
            Find<Button>("StartScan").Click += async delegate { await Scan(); };
            Find<Grid>("TitleArea").MouseLeftButtonDown += (sender, e) => {
                if (e.ClickCount == 2) ToggleMaximize(); else if (e.ButtonState == MouseButtonState.Pressed) Window.DragMove();
            };
            Window.DragOver += (sender, e) => {
                e.Effects = !busy && e.Data.GetDataPresent(DataFormats.FileDrop) ? DragDropEffects.Copy : DragDropEffects.None;
                e.Handled = true;
            };
            Window.Drop += async (sender, e) => {
                var paths = e.Data.GetData(DataFormats.FileDrop) as string[];
                if (!busy && paths != null && paths.Length > 0 && File.Exists(paths[0])) {
                    if (String.Equals(Path.GetExtension(paths[0]), ".srt", StringComparison.OrdinalIgnoreCase)) OpenSrt(paths[0]);
                    else await LoadVideo(paths[0]);
                }
            };
            Window.PreviewKeyDown += async (sender, e) => {
                if (e.Key == Key.Escape && busy) { Cancel(); e.Handled = true; return; }
                if (busy || (Keyboard.Modifiers & ModifierKeys.Control) == 0) return;
                if (e.Key == Key.O) PickVideo();
                else if (e.Key == Key.S) Export();
                else if (e.Key == Key.Enter) await Scan();
                else return;
                e.Handled = true;
            };
            Window.Closing += (sender, e) => {
                if (busy || loadingPreview) { e.Cancel = true; closing = true; Cancel(); }
                else if (!ConfirmDiscard()) { closing = false; e.Cancel = true; }
            };
            Window.Closed += delegate {
                try { Directory.Delete(temp); } catch (IOException) { } catch (UnauthorizedAccessException) { }
            };
            timeline.ValueChanged += delegate {
                if (sliderQuiet || busy || duration <= 0) return;
                previewRevision++;
                Label("PositionLabel", ShortTime(SeekPosition()) + " / " + ShortTime(duration));
                seekTimer.Stop(); seekTimer.Start();
            };
            seekTimer.Tick += async delegate { seekTimer.Stop(); await ShowPreview(SeekPosition()); };
            etaTimer.Tick += delegate { ShowEta(); };
            Find<Border>("MeterTrack").SizeChanged += delegate { DrawMeter(processedRatio); };
            region.SelectionChanged += delegate { if (!regionQuiet && region.SelectedIndex < 2) SetRegion(region.SelectedIndex); };
            Find<TextBox>("Search").TextChanged += delegate { RefreshFilter(); };
            Find<CheckBox>("FlaggedOnly").Checked += delegate { RefreshFilter(); };
            Find<CheckBox>("FlaggedOnly").Unchecked += delegate { RefreshFilter(); };
            review.CellEditEnding += (sender, e) => { if (e.EditAction == DataGridEditAction.Commit) dirty = true; };
            review.SelectionChanged += delegate { ReviewActions(); };
        }

        private void ToggleMaximize() { Window.WindowState = Window.WindowState == WindowState.Maximized ? WindowState.Normal : WindowState.Maximized; }

        private void SetRegion(int mode)
        {
            regionQuiet = true;
            region.SelectedIndex = mode;
            surface.Region = mode == 1 ? new Rect(.03, .70, .94, .28) : new Rect(.04, .827, .92, .145);
            regionQuiet = false;
        }

        private void RefreshFilter()
        {
            if (review.CommitEdit(DataGridEditingUnit.Cell, true) && review.CommitEdit(DataGridEditingUnit.Row, true))
                view.Refresh();
        }

        private bool ConfirmDiscard()
        {
            review.CommitEdit(DataGridEditingUnit.Cell, true);
            review.CommitEdit(DataGridEditingUnit.Row, true);
            return !dirty || MessageBox.Show(Window, "Discard subtitle changes that haven't been exported?", "AlamSub Studio",
                MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) == MessageBoxResult.Yes;
        }

        private async void PickVideo()
        {
            var picker = new OpenFileDialog { Filter = "Video|*.mp4;*.mkv;*.mov;*.webm;*.m4v;*.avi;*.ts;*.wmv|All files|*.*", Title = "Open a video" };
            if (picker.ShowDialog(Window) == true) await LoadVideo(picker.FileName);
        }

        public async Task LoadVideo(string path)
        {
            if (busy || !ConfirmDiscard()) return;
            ClearRows();
            video = path; output = null; duration = 0;
            previewRevision++; seekTimer.Stop();
            surface.Frame = null; Find<TextBlock>("EmptyPreview").Visibility = Visibility.Visible;
            SetRegion(0);
            DrawMeter(0);
            Label("SourceLabel", Path.GetFileName(path)); Label("Eta", "Opening video");
            Label("RunDetail", "Reading video details"); Label("Status", "Loading preview…");
            State(false);
            await ShowPreview(null);
        }

        private double SeekPosition() { return Math.Max(0, Math.Min(duration - .04, duration * timeline.Value / timeline.Maximum)); }

        private async Task ShowPreview(double? position)
        {
            if (video == null || loadingPreview || busy || closing) return;
            loadingPreview = true;
            int ticket = previewRevision;
            string png = Path.Combine(temp, Guid.NewGuid().ToString("N") + ".png");
            try
            {
                var result = await Engine("preview", new Dictionary<string, object> { {"video", video}, {"image",png}, {"time",position} }, null);
                if (ticket != previewRevision || busy || closing) return;
                if (Type(result) != "preview") { Label("Status", Get(result, "message")); Label("Eta", "Preview unavailable"); return; }
                var bitmap = new BitmapImage();
                bitmap.BeginInit(); bitmap.CacheOption = BitmapCacheOption.OnLoad; bitmap.UriSource = new Uri(png); bitmap.EndInit();
                bitmap.Freeze();
                surface.Frame = bitmap;
                Find<TextBlock>("EmptyPreview").Visibility = Visibility.Collapsed;
                duration = Number(result, "duration");
                double shown = Number(result, "time");
                Label("PositionLabel", ShortTime(shown) + " / " + ShortTime(duration));
                if (!position.HasValue)
                {
                    sliderQuiet = true;
                    timeline.Value = duration > 0 ? Math.Max(0, Math.Min(timeline.Maximum, shown / duration * timeline.Maximum)) : 0;
                    sliderQuiet = false;
                    Label("SourceLabel", Path.GetFileName(video) + "   ·   " + Get(result, "width") + " × " + Get(result, "height") + "   ·   " + ShortTime(duration));
                    Label("Eta", "Ready to scan"); Label("RunDetail", "Source duration  " + ShortTime(duration));
                    Label("Status", "Drag the rectangle around the subtitle line to refine detection.");
                    State(false);
                }
            }
            catch (Exception error) { if (!closing) Label("Status", error.Message); }
            finally
            {
                Delete(png); loadingPreview = false;
                if (closing && !busy) Window.Close();
                else if (ticket != previewRevision && !busy)
                {
                    if (duration <= 0) Window.Dispatcher.BeginInvoke(new Action(async () => await ShowPreview(null)));
                    else { seekTimer.Stop(); seekTimer.Start(); }
                }
            }
        }

        public async Task Scan()
        {
            if (busy || duration <= 0 || !ConfirmDiscard()) return;
            ClearRows();
            output = null;
            string draft = Path.Combine(temp, Guid.NewGuid().ToString("N") + ".srt");
            marker = Path.Combine(temp, Guid.NewGuid().ToString("N") + ".cancel");
            string cancel = marker;
            seekTimer.Stop(); DrawMeter(0);
            decoder = null; etaRemaining = null;
            clock.Restart(); etaTimer.Start();
            Label("Eta", "Starting scan"); Label("RunDetail", "Estimating after the first frames"); Label("DeviceLabel", "Initializing accelerator");
            State(true);
            try
            {
                Rect region = surface.Region;
                var job = new Dictionary<string, object> {
                    {"video", video}, {"output", draft}, {"cancel", cancel},
                    {"area", new[] {region.Left, region.Top, region.Right, region.Bottom}},
                    {"profile", new[] {"fast", "balanced", "precision"}[quality.SelectedIndex]},
                    {"hardware", new[] {"auto", "gpu", "cpu"}[hardware.SelectedIndex]}
                };
                var result = await Engine("extract", job, Progress);
                etaTimer.Stop(); etaRemaining = null;
                if (Type(result) == "done")
                {
                    ReadRows(draft, result.ContainsKey("flagged") ? result["flagged"] as IEnumerable : null);
                    dirty = true; DrawMeter(1);
                    Label("Eta", "Scan complete");
                    Label("RunDetail", "Finished in " + ShortTime(clock.Elapsed.TotalSeconds));
                    Device(result);
                    Label("Status", rows.Count + " subtitles ready  ·  " + rows.Count(cue => cue.Flag) + " flagged for review");
                }
                else
                {
                    DrawMeter(0);
                    Label("Eta", Type(result) == "cancelled" ? "Cancelled" : "Scan interrupted");
                    Label("RunDetail", "No new SRT exported");
                    Label("Status", Type(result) == "cancelled" ? "Scan cancelled." : Get(result, "message"));
                }
            }
            catch (Exception error)
            {
                etaTimer.Stop(); etaRemaining = null;
                Label("Eta", "Scan interrupted"); Label("Status", error.Message);
            }
            finally
            {
                etaTimer.Stop(); clock.Stop(); marker = null;
                Delete(cancel); Delete(draft); State(false);
                if (closing) Window.Close();
            }
        }

        private void Progress(Dictionary<string, object> message)
        {
            if (marker == null || File.Exists(marker)) return;
            double processed = Number(message, "seconds"), total = Number(message, "total"), work = Number(message, "work");
            string next = Get(message, "backend");
            if (next != decoder) { etaRemaining = null; decoder = next; }
            DrawMeter(total > 0 ? Math.Min(.99, Math.Max(0, processed / total)) : 0);
            Device(message);
            Label("Status", "Scanning " + ShortTime(processed) + " / " + ShortTime(total) + "  ·  " + Get(message, "cues") + " candidates");
            if (processed >= 2 && processed < total && work > .25)
            {
                etaRemaining = (total - processed) * work / processed;
                etaAnchor = clock.Elapsed.TotalSeconds;
            }
            ShowEta();
        }

        private void Device(Dictionary<string, object> message)
        {
            string backend = Get(message, "backend");
            string decode = backend == "nvidia" ? "NVIDIA NVDEC" : backend == "intel" ? "Intel Quick Sync" :
                backend == "graphics" ? "Direct3D video decode" : "CPU decode";
            string ocr = Get(message, "ocr");
            Label("DeviceLabel", decode + "  ·  OCR " + (String.IsNullOrEmpty(ocr) ? "waiting" : ocr));
        }

        private void ShowEta()
        {
            if (!busy || !etaRemaining.HasValue) return;
            double remaining = etaRemaining.Value - (clock.Elapsed.TotalSeconds - etaAnchor);
            Label("Eta", remaining <= 0 ? (processedRatio > .88 ? "Finalizing…" : "Updating estimate…") :
                ShortTime(Math.Ceiling(remaining)) + " remaining");
            Label("RunDetail", Math.Floor(processedRatio * 100) + "%  ·  Est. finish " + DateTime.Now.AddSeconds(Math.Max(0, remaining)).ToString("HH:mm:ss"));
        }

        private void DrawMeter(double ratio)
        {
            processedRatio = ratio;
            Find<Border>("MeterFill").Width = Find<Border>("MeterTrack").ActualWidth * ratio;
        }

        private void Cancel()
        {
            if (marker == null) return;
            File.WriteAllText(marker, "cancel");
            etaRemaining = null;
            Label("Eta", "Cancelling…");
            Find<Button>("CancelScan").IsEnabled = false;
        }

        private void State(bool value)
        {
            busy = value;
            bool loaded = duration > 0;
            foreach (var name in new[] {"OpenVideo", "OpenSrt", "Quality", "Hardware", "Region", "ResetRegion"})
                Find<FrameworkElement>(name).IsEnabled = !busy;
            Find<Button>("StartScan").IsEnabled = loaded && !busy;
            Find<Button>("CancelScan").Visibility = busy ? Visibility.Visible : Visibility.Collapsed;
            Find<Button>("CancelScan").IsEnabled = busy;
            timeline.IsEnabled = loaded && !busy;
            surface.Editable = loaded && !busy;
            review.IsReadOnly = busy;
            Find<Button>("ShowFile").IsEnabled = output != null && !busy;
            ReviewActions();
        }

        private void ReviewActions()
        {
            if (review == null) return;
            Label("ReviewTitle", rows.Count > 0 ? "Subtitles  ·  " + rows.Count : "Subtitles");
            Find<Button>("Export").IsEnabled = !busy && rows.Count > 0;
            Find<Button>("SeekCue").IsEnabled = !busy && duration > 0 && review.SelectedItem is Cue;
            Find<Button>("RemoveCue").IsEnabled = !busy && review.SelectedItem is Cue;
            Find<Button>("AddCue").IsEnabled = !busy && (duration > 0 || rows.Count > 0);
        }

        private void SeekCue()
        {
            var cue = review.SelectedItem as Cue;
            TimeSpan start, end;
            if (cue == null || duration <= 0 || !Parse(cue.Start, out start)) return;
            double position = start.TotalSeconds;
            if (Parse(cue.End, out end) && end > start) position += Math.Min(.25, (end - start).TotalSeconds / 2);
            timeline.Value = Math.Max(0, Math.Min(timeline.Maximum, position * timeline.Maximum / duration));
        }

        private void AddCue()
        {
            double start = duration > 0 ? SeekPosition() : 0;
            double end = duration > 0 ? Math.Min(duration, start + 1.5) : 1.5;
            var cue = new Cue {Id = rows.Count == 0 ? 1 : rows.Max(x => x.Id) + 1,
                Start = Stamp(TimeSpan.FromSeconds(start)), End = Stamp(TimeSpan.FromSeconds(end)), Text = ""};
            Find<TextBox>("Search").Clear(); Find<CheckBox>("FlaggedOnly").IsChecked = false;
            rows.Add(cue); dirty = true;
            review.SelectedItem = cue; review.ScrollIntoView(cue); ReviewActions();
        }

        private void ClearRows()
        {
            rows.Clear(); dirty = false;
            Find<TextBox>("Search").Clear(); Find<CheckBox>("FlaggedOnly").IsChecked = false;
            ReviewActions();
        }

        private void ReadRows(string path, IEnumerable flagged)
        {
            var flags = new HashSet<int>();
            if (flagged != null) foreach (object value in flagged) flags.Add(Convert.ToInt32(value, CultureInfo.InvariantCulture));
            var parsed = new List<Cue>();
            foreach (string block in Regex.Split(File.ReadAllText(path, Encoding.UTF8).Replace("\r\n", "\n").Trim(), @"\n[ \t]*\n"))
            {
                Match cue = Regex.Match(block, @"^(\d+)\s*\n(\d+:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d+:\d{2}:\d{2}[,.]\d{3})[^\n]*\n([\s\S]+)$");
                if (!cue.Success) throw new FormatException("This SRT contains an invalid timestamp or missing subtitle text.");
                parsed.Add(new Cue { Id = parsed.Count + 1, Start = cue.Groups[2].Value.Replace('.', ','), End = cue.Groups[3].Value.Replace('.', ','),
                    Text = cue.Groups[4].Value.Trim(), Flag = flags.Contains(Int32.Parse(cue.Groups[1].Value)) });
            }
            ClearRows();
            foreach (Cue cue in parsed) rows.Add(cue);
            if (rows.Count > 0) review.SelectedItem = rows[0];
            ReviewActions();
        }

        private void PickSrt()
        {
            var picker = new OpenFileDialog { Filter = "SubRip subtitles|*.srt", Title = "Open subtitles" };
            if (picker.ShowDialog(Window) == true) OpenSrt(picker.FileName);
        }

        private void OpenSrt(string path)
        {
            if (busy || !ConfirmDiscard()) return;
            try { ReadRows(path, null); Label("Status", "Opened " + Path.GetFileName(path)); }
            catch (Exception error) { Label("Status", error.Message); }
        }

        public bool ExportTo(string filename)
        {
            if (busy || rows.Count == 0) return false;
            review.CommitEdit(DataGridEditingUnit.Cell, true); review.CommitEdit(DataGridEditingUnit.Row, true);
            var cues = new List<Tuple<TimeSpan, TimeSpan, string>>();
            foreach (var cue in rows)
            {
                TimeSpan start, end;
                string text = (cue.Text ?? "").Trim();
                if (!Parse(cue.Start, out start) || !Parse(cue.End, out end) || end <= start || text.Length == 0 || Regex.IsMatch(text, @"\r?\n[ \t]*\r?\n"))
                { Label("Status", "Check the text or timestamp on cue " + cue.Id); return false; }
                cues.Add(Tuple.Create(start, end, text));
            }
            cues.Sort((a, b) => a.Item1.CompareTo(b.Item1));
            string stage = Path.Combine(Path.GetDirectoryName(filename), ".alamsub-" + Guid.NewGuid().ToString("N") + ".tmp");
            try
            {
                using (var writer = new StreamWriter(stage, false, new UTF8Encoding(false)))
                    for (int i = 0; i < cues.Count; i++)
                    {
                        writer.WriteLine(i + 1); writer.WriteLine(Stamp(cues[i].Item1) + " --> " + Stamp(cues[i].Item2));
                        writer.WriteLine(cues[i].Item3); writer.WriteLine();
                    }
                if (File.Exists(filename)) File.Replace(stage, filename, null); else File.Move(stage, filename);
                output = filename; dirty = false; State(false);
                Label("Status", "Exported " + cues.Count + " entries  ·  " + Path.GetFileName(filename));
                return true;
            }
            catch (Exception error) { Label("Status", error.Message); return false; }
            finally { Delete(stage); }
        }

        private void Export()
        {
            if (busy || rows.Count == 0) return;
            var picker = new SaveFileDialog { Filter = "SubRip subtitles|*.srt", DefaultExt = ".srt", AddExtension = true,
                FileName = video == null ? "subtitles.srt" : Path.GetFileNameWithoutExtension(video) + ".srt",
                InitialDirectory = video == null ? null : Path.GetDirectoryName(video) };
            if (picker.ShowDialog(Window) == true) ExportTo(picker.FileName);
        }

        private async Task<Dictionary<string, object>> Engine(string mode, Dictionary<string, object> request,
            Action<Dictionary<string, object>> onProgress)
        {
            string script = Path.Combine(root, "engine.py");
            string python = Path.Combine(root, ".venv", "Scripts", "python.exe");
            string job = Path.Combine(temp, Guid.NewGuid().ToString("N") + ".json");
            if (!File.Exists(script) || !File.Exists(python)) throw new InvalidOperationException("Set up the .venv environment beside engine.py first. See README.md.");
            File.WriteAllText(job, serializer.Serialize(request), new UTF8Encoding(false));
            try
            {
                using (var process = new Process())
                {
                    process.StartInfo = new ProcessStartInfo(python, "-B -X utf8 \"" + script + "\" " + mode + " \"" + job + "\"")
                    {
                        WorkingDirectory = Path.GetDirectoryName(script), UseShellExecute = false, CreateNoWindow = true,
                        RedirectStandardOutput = true, RedirectStandardError = true,
                        StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
                    };
                    process.Start();
                    Task<string> errors = process.StandardError.ReadToEndAsync();
                    Dictionary<string, object> result = null;
                    while (true)
                    {
                        string line = await process.StandardOutput.ReadLineAsync();
                        if (line == null) break;
                        if (!line.StartsWith("{", StringComparison.Ordinal)) continue;
                        var message = serializer.Deserialize<Dictionary<string, object>>(line);
                        if (Type(message) == "progress") { if (onProgress != null) onProgress(message); }
                        else result = message;
                    }
                    string error = await errors;
                    await Task.Run(new Action(process.WaitForExit));
                    if (result != null) return result;
                    throw new InvalidOperationException(String.IsNullOrWhiteSpace(error) ? "The engine closed unexpectedly." : error.Trim().Split('\n').Last().Trim());
                }
            }
            finally { Delete(job); }
        }

        private static string Type(Dictionary<string, object> message) { return Get(message, "type"); }
        private static string Get(Dictionary<string, object> message, string key)
        {
            object value;
            return message.TryGetValue(key, out value) ? Convert.ToString(value, CultureInfo.InvariantCulture) : "";
        }
        private static double Number(Dictionary<string, object> message, string key) { return Convert.ToDouble(message[key], CultureInfo.InvariantCulture); }
        private static string ShortTime(double seconds)
        {
            TimeSpan time = TimeSpan.FromSeconds(Math.Max(0, seconds));
            return time.ToString(time.TotalHours >= 1 ? @"h\:mm\:ss" : @"mm\:ss", CultureInfo.InvariantCulture);
        }
        private static string Stamp(TimeSpan time) { return time.ToString(@"hh\:mm\:ss\,fff", CultureInfo.InvariantCulture); }
        private static bool Parse(string text, out TimeSpan time)
        {
            return TimeSpan.TryParseExact((text ?? "").Replace(',', '.'), @"hh\:mm\:ss\.fff", CultureInfo.InvariantCulture, out time);
        }
        private static void Delete(string path)
        {
            try { File.Delete(path); } catch (IOException) { } catch (UnauthorizedAccessException) { }
        }
    }

    internal sealed class VideoSurface : FrameworkElement
    {
        private BitmapSource frame;
        private Rect region = new Rect(.04, .827, .92, .145);
        private Point? origin;
        public event EventHandler RegionChanged;
        public bool Editable { get; set; }
        public BitmapSource Frame { get { return frame; } set { frame = value; InvalidateVisual(); } }
        public Rect Region { get { return region; } set { region = value; InvalidateVisual(); } }

        private Rect Picture()
        {
            if (frame == null) return Rect.Empty;
            double scale = Math.Min(ActualWidth / frame.PixelWidth, ActualHeight / frame.PixelHeight);
            double width = frame.PixelWidth * scale, height = frame.PixelHeight * scale;
            return new Rect((ActualWidth - width) / 2, (ActualHeight - height) / 2, width, height);
        }

        protected override void OnRender(DrawingContext drawing)
        {
            Rect bounds = Picture();
            if (bounds.IsEmpty || bounds.Width == 0 || bounds.Height == 0) return;
            drawing.DrawImage(frame, bounds);
            Rect box = new Rect(bounds.Left + bounds.Width * region.Left, bounds.Top + bounds.Height * region.Top,
                bounds.Width * region.Width, bounds.Height * region.Height);
            var outside = new CombinedGeometry(GeometryCombineMode.Exclude, new RectangleGeometry(bounds), new RectangleGeometry(box));
            drawing.DrawGeometry(new SolidColorBrush(Color.FromArgb(100, 6, 8, 11)), null, outside);
            var pen = new Pen(new SolidColorBrush(Color.FromRgb(200, 250, 147)), 1.2);
            drawing.DrawRectangle(null, pen, box);
        }

        private Point Normalize(Point p, Rect b)
        {
            return new Point(Math.Max(0, Math.Min(1, (p.X - b.X) / b.Width)), Math.Max(0, Math.Min(1, (p.Y - b.Y) / b.Height)));
        }

        protected override void OnMouseLeftButtonDown(MouseButtonEventArgs e)
        {
            Rect bounds = Picture();
            if (!Editable || bounds.IsEmpty || !bounds.Contains(e.GetPosition(this))) return;
            origin = Normalize(e.GetPosition(this), bounds);
            CaptureMouse(); e.Handled = true;
        }

        protected override void OnMouseMove(MouseEventArgs e)
        {
            if (!origin.HasValue || e.LeftButton != MouseButtonState.Pressed) return;
            Point end = Normalize(e.GetPosition(this), Picture());
            Rect selected = new Rect(origin.Value, end);
            if (selected.Width < .05 || selected.Height < .025) return;
            Region = selected;
            if (RegionChanged != null) RegionChanged(this, EventArgs.Empty);
        }

        protected override void OnMouseLeftButtonUp(MouseButtonEventArgs e)
        {
            if (!origin.HasValue) return;
            origin = null; ReleaseMouseCapture(); e.Handled = true;
        }
    }
}
